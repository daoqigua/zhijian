#!/usr/bin/env python3
"""Reproducible local conversion benchmark; string agreement is diagnostic only."""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from importlib import metadata
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from semantic.benchmark import match_formulas
from semantic.evaluate import evaluate_documents
from semantic.pipeline import atomic_json


def normalize_latex(value):
    # Only ignore whitespace and the standalone displaystyle control word.
    return re.sub(r'\s+', '', re.sub(r'\\displaystyle(?![A-Za-z])', '', value or ''))


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _f1(precision, recall):
    if precision is None or recall is None:
        return None
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def _validate_source(document, truth, digest, pages):
    if document.get('source', {}).get('sha256') != digest:
        raise ValueError('Converted IR belongs to another PDF (SHA256 mismatch).')
    if document.get('source', {}).get('pages') != pages:
        raise ValueError('Converted IR page count does not match the source PDF.')
    if truth.get('source_sha256') != digest:
        raise ValueError('Ground truth belongs to another PDF (SHA256 mismatch).')
    identities = set()
    partitions = {}
    for row in truth.get('formulas', []):
        key = row.get('formula_id')
        if not key or key in identities:
            raise ValueError('Ground truth requires unique nonempty formula_id values.')
        identities.add(key)
        if row.get('source_sha256', digest) != digest:
            raise ValueError('Ground-truth formula belongs to another PDF.')
        page = row.get('page')
        if type(page) is not int or not 0 <= page < pages:
            raise ValueError('Ground-truth page outside actual source PDF; supply a remapped subset.')
        box = row.get('bbox')
        if not box or len(box) != 4 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in box) or box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError('Ground truth requires valid PDF-point bounding boxes.')
        group, split = row.get('source_group', 'unspecified'), row.get('split', 'unspecified')
        partitions.setdefault(group, set()).add(split)
    if any(len(splits) > 1 for splits in partitions.values()):
        raise ValueError('A source_group leaks across split partitions.')
    predicted_ids = [row.get('id') for row in document.get('formulas', [])]
    if any(not value for value in predicted_ids) or len(set(predicted_ids)) != len(predicted_ids):
        raise ValueError('Converted IR requires unique nonempty formula IDs.')
    return {key: sorted(values) for key, values in sorted(partitions.items())}


def evaluate_benchmark(document, truth, pdf_sha256, source_pages):
    partitions = _validate_source(document, truth, pdf_sha256, source_pages)
    predictions, references = document.get('formulas', []), truth.get('formulas', [])
    matches = match_formulas(predictions, references)
    sensitivity = {}
    for threshold in (.25, .5, .75):
        selected = matches if threshold == .5 else match_formulas(predictions, references, threshold=threshold)
        count = sum(row['prediction'] is not None for row in selected)
        precision, recall = _ratio(count, len(predictions)), _ratio(count, len(references))
        sensitivity[str(threshold)] = {'matched': count, 'missing': len(references) - count,
                                       'spurious': len(predictions) - count,
                                       'precision': precision, 'recall': recall,
                                       'f1': _f1(precision, recall)}
    used = set()
    rows, mapped = [], []
    word_objects = {}
    for entry in (document.get('export') or {}).get('formula_manifest', []):
        word_objects.setdefault(entry.get('formula_id'), []).append({
            'kind': entry.get('kind'), 'paths': deepcopy(entry.get('paths') or [])})
    for match in matches:
        ref, pred = match['reference'], match['prediction']
        usable = pred is not None and pred.get('status') != 'image' and bool(pred.get('latex'))
        exact = bool(usable and ref.get('latex') and pred.get('latex') == ref.get('latex'))
        normalized = bool(usable and ref.get('latex') and normalize_latex(pred.get('latex')) == normalize_latex(ref.get('latex')))
        if pred is not None:
            used.add(pred['id'])
            mapped.append(dict(deepcopy(pred), id=ref['formula_id']))
        rows.append({'id': ref['formula_id'], 'page': ref['page'],
                     'kind': 'inline' if ref.get('inline') else 'display',
                     'reference_latex': ref.get('latex'),
                     'prediction_latex': pred.get('latex') if pred is not None else None,
                     'source_group': ref.get('source_group'), 'split': ref.get('split'),
                     'word_objects': word_objects.get(pred['id'], []) if pred is not None else [],
                     'matched_prediction_id': pred['id'] if pred is not None else None,
                     'iou': match['overlap'], 'exact_match': exact, 'normalized_match': normalized,
                     'status': 'missed' if pred is None else ('image_fallback' if not usable else 'matched'),
                     'prediction_status': pred.get('status') if pred is not None else None,
                     'sourcecrop': {'pdf_sha256': pdf_sha256, 'page': ref['page'], 'bbox': ref['bbox'],
                                    'prediction_crop': pred.get('crop') if pred is not None else None}})
    spurious = [p for p in predictions if p['id'] not in used]
    # Prevent accidental ID collision with a reference when scoring external adjudication.
    mapped.extend(dict(deepcopy(pred), id='__unmatched_prediction__' + pred['id']) for pred in spurious)
    external_doc = dict(deepcopy(document), formulas=mapped)
    independent = (truth.get('human_adjudicated') is True and truth.get('independent_holdout') is True
                   and bool(references) and all(ref.get('split') == 'holdout' for ref in references))
    adjudication = evaluate_documents(external_doc, truth, held_out=independent,
                                     export_report=document.get('export'))
    matched = len(used)
    exact = sum(row['exact_match'] for row in rows)
    normalized = sum(row['normalized_match'] for row in rows)
    splits = {}
    for kind in ('inline', 'display'):
        subset = [row for row in rows if row['kind'] == kind]
        detected = sum(row['matched_prediction_id'] is not None for row in subset)
        false = sum(('inline' if pred.get('inline') else 'display') == kind for pred in spurious)
        precision, recall = _ratio(detected, detected + false), _ratio(detected, len(subset))
        splits[kind] = {'references': len(subset), 'matched': detected, 'missing': len(subset) - detected,
                        'spurious': false, 'precision': precision, 'recall': recall,
                        'f1': _f1(precision, recall),
                        'image_fallbacks': sum(row['status'] == 'image_fallback' for row in subset),
                        'exact_matches': sum(row['exact_match'] for row in subset),
                        'normalized_matches': sum(row['normalized_match'] for row in subset),
                        'exact_coverage': _ratio(sum(row['exact_match'] for row in subset), len(subset)),
                        'normalized_coverage': _ratio(sum(row['normalized_match'] for row in subset), len(subset))}
    detection_precision = _ratio(matched, len(predictions))
    detection_recall = _ratio(matched, len(references))
    return {'counts': {'references': len(references), 'predictions': len(predictions),
                       'ir_blocks': len(document.get('blocks', [])),
                       'prediction_inline': sum(bool(pred.get('inline')) for pred in predictions),
                       'prediction_display': sum(not pred.get('inline', False) for pred in predictions),
                       'prediction_statuses': dict(Counter(pred.get('status', 'unknown') for pred in predictions)),
                       'matched_image_fallbacks': sum(row['status'] == 'image_fallback' for row in rows)},
            'detection': {'matched': matched, 'missing': len(references) - matched,
                          'spurious': len(spurious), 'precision': detection_precision,
                          'recall': detection_recall,
                          'f1': _f1(detection_precision, detection_recall)},
            'detection_sensitivity': sensitivity,
            'latex': {'exact_matches': exact, 'normalized_matches': normalized,
                      'exact_coverage': _ratio(exact, len(references)),
                      'normalized_coverage': _ratio(normalized, len(references)),
                      'normalization': 'whitespace and standalone \\displaystyle only; no algebraic simplification'},
            'by_kind': splits, 'source_group_partitions': partitions,
            'source_pages': source_pages, 'annotated_pages': sorted({row['page'] for row in references}),
            'false_positive_prediction_ids': [pred['id'] for pred in spurious],
            'per_reference': rows, 'external_adjudication': adjudication,
            'scientific_accuracy': {'status': 'externally_adjudicated' if independent and not adjudication['recognition']['unresolved'] else 'unresolved',
                                    'note': 'LaTeX agreement is diagnostic, not scientific correctness.'},
            'export_correctness': {'status': 'externally_adjudicated' if independent and not adjudication['export']['unresolved'] else 'unresolved',
                                   'note': 'Native equation counts do not establish correct editable export.'},
            'holdout_metrics_passed': bool(independent and adjudication['release_qualified']),
            'release_qualified': False}


def count_native_equations(path):
    if not Path(path).is_file():
        return None
    with ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read('word/document.xml'))
    return sum(1 for _ in root.iter('{http://schemas.openxmlformats.org/officeDocument/2006/math}oMath'))


def verify_formula_manifest(path, document, export):
    """Check recorded formula locations against the exact exported DOCX."""
    from lxml import etree
    try:
        if not isinstance(export.get('formula_manifest'), list) or not export.get('docx_sha256'):
            raise ValueError('Formula export manifest is missing')
        with open(path, 'rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != export.get('docx_sha256'):
            raise ValueError('DOCX SHA-256 does not match export manifest')
        with ZipFile(path) as archive:
            root = etree.fromstring(archive.read('word/document.xml'))
        namespaces = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
                      'm': 'http://schemas.openxmlformats.org/officeDocument/2006/math'}
        manifest = export.get('formula_manifest')
        expected = {formula['id'] for formula in document.get('formulas', [])}
        occurrence_counts = Counter()
        def visit(value):
            if isinstance(value, dict):
                if value.get('formula_id') in expected:
                    occurrence_counts[value['formula_id']] += 1
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
        visit(document.get('blocks', []))
        for formula_id in expected:
            if not occurrence_counts[formula_id]:
                occurrence_counts[formula_id] = 1
        manifest_counts = Counter()
        seen, paths = set(), set()
        for entry in manifest:
            fid, kind = entry['formula_id'], entry['kind']
            if fid not in expected or kind not in ('native', 'image', 'missing'):
                raise ValueError('Unknown formula or export kind')
            if kind != 'native':
                raise ValueError('Formula manifest contains non-native or missing output; its location is not verified')
            seen.add(fid)
            manifest_counts[fid] += 1
            node_paths = entry['paths']
            if not isinstance(node_paths, list) or (kind == 'native' and not node_paths):
                raise ValueError('Invalid formula paths')
            if kind != 'native' and node_paths:
                raise ValueError('Non-native formula has native paths')
            for node_path in node_paths:
                if node_path in paths:
                    raise ValueError('Duplicate formula path')
                nodes = root.xpath(node_path, namespaces=namespaces)
                if len(nodes) != 1 or nodes[0].tag != '{%s}oMath' % namespaces['m']:
                    raise ValueError('Formula path does not identify a native equation')
                paths.add(node_path)
        if (seen != expected or manifest_counts != occurrence_counts
                or len(paths) != len(root.xpath('//m:oMath', namespaces=namespaces))):
            raise ValueError('Formula manifest does not cover the document')
        return {'ok': True, 'docx_sha256': digest, 'native_objects': len(paths)}
    except (OSError, ValueError, KeyError, TypeError, BadZipFile, etree.Error) as exc:
        return {'ok': False, 'reason': str(exc)}


def delivery_gate(metrics, actual_native):
    return {'release_qualified': False,
            'reason': 'DOCX per-formula mapping and rendered output have not been independently verified.'}


def run_conversion(command, output_dir, timeout, sample_interval=2):
    """Direct file redirection avoids pipe backpressure, even for verbose engines."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stdout, stderr = output_dir / 'conversion.stdout.log', output_dir / 'conversion.stderr.log'
    try:
        import psutil
    except ImportError:
        psutil = None
    smi = shutil.which('nvidia-smi')
    gpu = {'scope': 'whole_device_total_not_process_memory', 'available': bool(smi),
           'sample_interval_seconds': sample_interval, 'samples': [], 'peak_used_mib_by_device': {}}
    rss, timed_out = None, False
    start, next_sample = time.perf_counter(), 0
    with stdout.open('wb') as out, stderr.open('wb') as err:
        process = subprocess.Popen(command, cwd=ROOT, stdout=out, stderr=err)
        while process.poll() is None:
            elapsed = time.perf_counter() - start
            if elapsed >= timeout:
                timed_out = True
                if psutil:
                    try:
                        for child in psutil.Process(process.pid).children(recursive=True):
                            child.kill()
                    except psutil.Error:
                        pass
                elif os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True, timeout=10)
                process.kill()
                break
            if psutil:
                try:
                    parent = psutil.Process(process.pid)
                    processes = [parent] + parent.children(recursive=True)
                    current = sum(child.memory_info().rss for child in processes if child.is_running())
                    rss = max(rss or 0, current)
                except psutil.Error:
                    pass
            if smi and elapsed >= next_sample:
                next_sample = elapsed + sample_interval
                try:
                    response = subprocess.run([smi, '--query-gpu=index,memory.used,memory.total', '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=min(3, max(.01, timeout - elapsed)))
                    for line in response.stdout.splitlines():
                        index, used, total = [item.strip() for item in line.split(',')]
                        used, total = float(used), float(total)
                        gpu['samples'].append({'elapsed_seconds': elapsed, 'device': index, 'used_mib': used, 'total_mib': total})
                        gpu['peak_used_mib_by_device'][index] = max(gpu['peak_used_mib_by_device'].get(index, 0), used)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    gpu['sampling_error'] = 'nvidia-smi unavailable, unsupported, or timed out'
            time.sleep(min(.1, max(.001, timeout - (time.perf_counter() - start))))
        process.wait()
    return {'command': command, 'cached': False, 'wall_seconds': time.perf_counter() - start,
            'returncode': process.returncode, 'timed_out': timed_out,
            'peak_rss_bytes': rss, 'rss_scope': 'sampled_sum_of_process_and_descendants; may count shared pages more than once',
            'psutil_available': psutil is not None, 'gpu_memory': gpu,
            'stdout_log': str(stdout), 'stderr_log': str(stderr)}


def runtime_versions():
    versions = {'python': sys.version, 'executable': sys.executable, 'platform': platform.platform()}
    for package in ('paddlepaddle-gpu', 'paddlepaddle', 'paddleocr', 'paddlex', 'docling', 'torch', 'transformers', 'PyMuPDF', 'psutil'):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, choices=('paddle', 'docling'))
    parser.add_argument('--pdf', required=True, type=Path)
    parser.add_argument('--ground-truth', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--timeout', type=float, default=3600)
    parser.add_argument('--reuse', action='store_true', help='Evaluate an existing matching-source IR without running a model')
    parser.add_argument('--ir', type=Path, help='Existing IR path (requires --reuse); assets need not be moved')
    args = parser.parse_args(argv)
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        parser.error('--timeout must be a positive finite number')
    if args.ir and not args.reuse:
        parser.error('--ir requires --reuse')
    pdf, gt, output = args.pdf.resolve(), args.ground_truth.resolve(), args.output_dir.resolve()
    ir_path = args.ir.resolve() if args.ir else output / 'converted.semantic.json'
    docx_path = Path(str(ir_path).removesuffix('.semantic.json') + '.docx') if args.ir else output / 'converted.docx'
    report_path, conversion_path = output / 'benchmark_report.json', output / 'conversion.json'
    protected = {pdf, gt}
    if any(path in protected for path in (report_path, conversion_path, output / 'summary.md', output / 'conversion.stdout.log', output / 'conversion.stderr.log', docx_path, ir_path)):
        parser.error('Output paths would overwrite a source fixture; use another output directory.')
    output.mkdir(parents=True, exist_ok=True)
    conversion_command = [sys.executable, str(ROOT / 'scripts' / 'semantic_convert.py'), str(pdf), '--out', str(docx_path), '--engine', args.engine, '--json']
    report = {'schema_version': 1, 'created_at_utc': datetime.now(timezone.utc).isoformat(),
              'engine': args.engine, 'runtime_versions': runtime_versions(),
              'pdf': str(pdf), 'ground_truth': str(gt), 'ir': str(ir_path),
              'exact_commands': {'benchmark': [sys.executable, str(Path(__file__).resolve())] + (list(argv) if argv is not None else sys.argv[1:]),
                                 'conversion_expected': conversion_command, 'conversion_executed': None},
              'release_qualified': False}
    try:
        import fitz
        digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
        gt_bytes = gt.read_bytes()
        truth = json.loads(gt_bytes.decode('utf-8-sig'))
        with fitz.open(pdf) as source:
            pages = len(source)
        report.update(pdf_sha256=digest, ground_truth_sha256=hashlib.sha256(gt_bytes).hexdigest(), source_pages=pages)
        # Validate labels before launching a potentially expensive conversion.
        _validate_source({'source': {'sha256': digest, 'pages': pages}, 'formulas': []}, truth, digest, pages)
        if args.reuse:
            previous = json.loads(conversion_path.read_text(encoding='utf-8')) if conversion_path.is_file() else None
            valid_previous = previous and previous.get('pdf_sha256') == digest and previous.get('engine') == args.engine and previous.get('ir_sha256') == hashlib.sha256(ir_path.read_bytes()).hexdigest()
            report['conversion'] = {'cached': True, 'wall_seconds': None,
                                    'cached_conversion_wall_seconds': previous.get('wall_seconds') if valid_previous else None,
                                    'cached_conversion_metadata': previous if valid_previous else None,
                                    'note': 'No conversion executed; historical time and resource use are unknown unless a matching conversion.json exists.'}
        else:
            if ir_path.exists() or docx_path.exists():
                raise ValueError('Conversion outputs already exist; use --reuse or a fresh output directory.')
            report['exact_commands']['conversion_executed'] = conversion_command
            conversion = run_conversion(conversion_command, output, args.timeout)
            conversion.update(pdf_sha256=digest, engine=args.engine)
            if ir_path.is_file():
                conversion['ir_sha256'] = hashlib.sha256(ir_path.read_bytes()).hexdigest()
            atomic_json(conversion_path, conversion)
            report['conversion'] = conversion
            if conversion['returncode'] or conversion['timed_out']:
                raise RuntimeError('Conversion failed or timed out; inspect conversion logs.')
        started = time.perf_counter()
        document = json.loads(ir_path.read_text(encoding='utf-8-sig'))
        if document.get('engine') != args.engine:
            raise ValueError('Existing IR engine does not match --engine.')
        report['ir_sha256'] = hashlib.sha256(ir_path.read_bytes()).hexdigest()
        report['metrics'] = evaluate_benchmark(document, truth, digest, pages)
        actual_native = count_native_equations(docx_path)
        if actual_native is None:
            raise ValueError('Benchmark DOCX is missing; release qualification requires the actual Word file.')
        report['export'] = {'actual_native_equations': actual_native,
                            'docx': str(docx_path), 'reported_export_counts': document.get('export'),
                            'correctness': 'unresolved unless independently adjudicated per formula'}
        report['export']['manifest_check'] = verify_formula_manifest(docx_path, document, document.get('export') or {})
        metrics = report['metrics']
        report['delivery_gate'] = delivery_gate(metrics, actual_native)
        report['evaluation_seconds'] = time.perf_counter() - started
        report['release_qualified'] = report['delivery_gate']['release_qualified']
        report['status'] = 'evaluated'
        atomic_json(report_path, report)
        metrics = report['metrics']
        (output / 'summary.md').write_text(
            '# 语义公式基准结果\n\n'
            f"引擎：{args.engine}；PDF 页数：{pages}；标注公式：{metrics['counts']['references']}。\n\n"
            f"检测：{metrics['detection']}\n\nLaTeX 字符串匹配：{metrics['latex']}\n\n"
            f"实际原生公式数：{report['export']['actual_native_equations']}。\n\n"
            '字符串一致和原生公式数量不能证明科学正确性或导出正确性。未经独立人工验收时，发布资格为 false。\n', encoding='utf-8')
        print(str(report_path))
        return 0
    except Exception as exc:
        report.update(status='failed', error_type=type(exc).__name__, error=str(exc))
        atomic_json(report_path, report)
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
