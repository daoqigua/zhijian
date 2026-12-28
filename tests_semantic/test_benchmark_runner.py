import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]


class BenchmarkRunnerTests(unittest.TestCase):
    def runner(self):
        path = ROOT / 'scripts' / 'run_semantic_benchmark.py'
        self.assertTrue(path.is_file(), 'benchmark CLI has not been implemented')
        spec = importlib.util.spec_from_file_location('benchmark_runner', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def fixture(self):
        truth = {'source_sha256': 'digest', 'human_adjudicated': False, 'formulas': [
            {'formula_id': 'a', 'source_sha256': 'digest', 'page': 0, 'bbox': [0, 0, 10, 10],
             'latex': 'x+1', 'inline': True, 'source_group': 'one', 'split': 'holdout'},
            {'formula_id': 'b', 'source_sha256': 'digest', 'page': 0, 'bbox': [0, 20, 10, 30],
             'latex': 'y=2', 'inline': False, 'source_group': 'one', 'split': 'holdout'},
            {'formula_id': 'c', 'source_sha256': 'digest', 'page': 0, 'bbox': [0, 40, 10, 50],
             'latex': 'z=3', 'inline': True, 'source_group': 'one', 'split': 'holdout'}]}
        doc = {'source': {'sha256': 'digest', 'pages': 1}, 'engine': 'paddle', 'blocks': [], 'formulas': [
            {'id': 'p1', 'page': 0, 'bbox': [0, 0, 10, 10], 'latex': r'\displaystyle x + 1', 'inline': True, 'status': 'review'},
            {'id': 'p2', 'page': 0, 'bbox': [0, 20, 10, 30], 'latex': 'y=2', 'inline': False, 'status': 'image'},
            {'id': 'extra', 'page': 0, 'bbox': [20, 0, 30, 10], 'latex': 'q', 'inline': True, 'status': 'accepted'}]}
        return doc, truth

    def test_every_reference_denominator_images_and_spurious_are_separate(self):
        runner = self.runner()
        doc, truth = self.fixture()
        before = copy.deepcopy((doc, truth))
        result = runner.evaluate_benchmark(doc, truth, 'digest', 1)
        self.assertEqual(result['counts']['references'], 3)
        self.assertEqual(result['detection'], {'matched': 2, 'missing': 1, 'spurious': 1,
                                             'precision': 2 / 3, 'recall': 2 / 3,
                                             'f1': 2 / 3})
        self.assertEqual(result['latex']['exact_matches'], 0)
        self.assertEqual(result['latex']['normalized_matches'], 1)
        self.assertEqual(result['latex']['normalized_coverage'], 1 / 3)
        self.assertEqual(result['counts']['matched_image_fallbacks'], 1)
        self.assertEqual(result['false_positive_prediction_ids'], ['extra'])
        self.assertEqual(result['by_kind']['inline']['references'], 2)
        self.assertEqual(result['per_reference'][1]['status'], 'image_fallback')
        self.assertEqual(result['per_reference'][2]['status'], 'missed')
        self.assertEqual(result['per_reference'][0]['reference_latex'], 'x+1')
        self.assertEqual(result['per_reference'][0]['prediction_latex'], r'\displaystyle x + 1')
        self.assertIsNone(result['per_reference'][2]['prediction_latex'])
        self.assertFalse(result['release_qualified'])
        self.assertEqual(before, (doc, truth))

    def test_detection_reports_threshold_sensitivity(self):
        runner = self.runner()
        doc, truth = self.fixture()
        doc['formulas'][0]['bbox'] = [0, 0, 10, 20]
        result = runner.evaluate_benchmark(doc, truth, 'digest', 1)
        sensitivity = result['detection_sensitivity']
        self.assertEqual(sensitivity['0.5']['matched'], 2)
        self.assertEqual(sensitivity['0.75']['matched'], 1)
        self.assertEqual(sensitivity['0.5']['f1'], 2 / 3)
        self.assertLess(sensitivity['0.75']['f1'], sensitivity['0.5']['f1'])
        self.assertEqual(result['detection']['matched'], sensitivity['0.5']['matched'])

    def test_reference_rows_include_word_manifest_entries(self):
        runner = self.runner()
        doc, truth = self.fixture()
        doc['export'] = {'formula_manifest': [{'formula_id': 'p1', 'kind': 'native',
                                               'paths': ['/w:document/w:body/w:p[1]/m:oMath']}]}
        result = runner.evaluate_benchmark(doc, truth, 'digest', 1)
        self.assertEqual(result['per_reference'][0]['word_objects'],
                         [{'kind': 'native', 'paths': ['/w:document/w:body/w:p[1]/m:oMath']}])
        self.assertEqual(result['per_reference'][2]['word_objects'], [])

    def test_normalization_does_not_drop_math_or_simplify(self):
        runner = self.runner()
        self.assertEqual(runner.normalize_latex(r'\displaystyle x + 1'), 'x+1')
        self.assertNotEqual(runner.normalize_latex('x+x'), runner.normalize_latex('2x'))
        self.assertNotEqual(runner.normalize_latex(r'\displaystyles x'), 'x')
        self.assertNotEqual(runner.normalize_latex('x_{1}'), runner.normalize_latex('x_1'))

    def test_refuses_mismatched_hash_pages_and_leaking_source_groups(self):
        runner = self.runner()
        doc, truth = self.fixture()
        with self.assertRaises(ValueError):
            runner.evaluate_benchmark(doc, truth, 'other', 1)
        truth['formulas'][0]['source_sha256'] = 'other'
        with self.assertRaises(ValueError):
            runner.evaluate_benchmark(doc, truth, 'digest', 1)
        truth['formulas'][0]['source_sha256'] = 'digest'
        truth['formulas'][0]['page'] = 1
        with self.assertRaises(ValueError):
            runner.evaluate_benchmark(doc, truth, 'digest', 1)
        truth['formulas'][0]['page'] = 0
        truth['formulas'][0]['split'] = 'calibration'
        with self.assertRaises(ValueError):
            runner.evaluate_benchmark(doc, truth, 'digest', 1)

    def test_duplicate_detections_are_one_to_one_false_positives(self):
        runner = self.runner()
        doc, truth = self.fixture()
        duplicate = dict(doc['formulas'][0], id='duplicate')
        doc['formulas'].append(duplicate)
        result = runner.evaluate_benchmark(doc, truth, 'digest', 1)
        self.assertEqual(result['detection']['matched'], 2)
        self.assertEqual(result['detection']['spurious'], 2)
        self.assertEqual(len(result['per_reference']), 3)

    def test_native_equations_are_counted_from_actual_docx(self):
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'test.docx'
            with ZipFile(target, 'w') as archive:
                archive.writestr('word/document.xml', '<w:document xmlns:w="urn:w" xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:oMath/><m:oMathPara><m:oMath/></m:oMathPara></w:document>')
            self.assertEqual(runner.count_native_equations(target), 2)

    def test_equation_count_alone_cannot_qualify_delivery(self):
        runner = self.runner()
        result = runner.delivery_gate({'release_qualified': True}, actual_native=1)
        self.assertFalse(result['release_qualified'])
        self.assertIn('per-formula', result['reason'])

    def test_holdout_metrics_do_not_claim_delivery_qualification(self):
        runner = self.runner()
        doc, truth = self.fixture()
        truth['human_adjudicated'] = truth['independent_holdout'] = True
        adjudication = {'release_qualified': True, 'recognition': {'unresolved': 0},
                        'export': {'unresolved': 0}}
        with patch.object(runner, 'evaluate_documents', return_value=adjudication):
            report = runner.evaluate_benchmark(doc, truth, 'digest', 1)
        self.assertTrue(report['holdout_metrics_passed'])
        self.assertFalse(report['release_qualified'])

    def test_manifest_rejects_changed_docx_and_duplicate_paths(self):
        from semantic.export import export_docx
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / 'output.docx'
            document = {'formulas': [{'id': 'f', 'latex': 'x'}],
                        'blocks': [{'type': 'formula', 'formula_id': 'f'}]}
            export = export_docx(document, docx)
            self.assertTrue(runner.verify_formula_manifest(docx, document, export)['ok'])
            duplicate = copy.deepcopy(export)
            duplicate['formula_manifest'].append(copy.deepcopy(duplicate['formula_manifest'][0]))
            self.assertFalse(runner.verify_formula_manifest(docx, document, duplicate)['ok'])
            with docx.open('ab') as stream:
                stream.write(b'changed')
            self.assertFalse(runner.verify_formula_manifest(docx, document, export)['ok'])

    def test_image_fallback_is_reported_as_unverified(self):
        from semantic.export import export_docx
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / 'output.docx'
            document = {'formulas': [{'id': 'f', 'latex': ''}],
                        'blocks': [{'type': 'formula', 'formula_id': 'f'}]}
            export = export_docx(document, docx)
            check = runner.verify_formula_manifest(docx, document, export)
            self.assertFalse(check['ok'])
            self.assertIn('non-native', check['reason'])

    def test_corrupt_docx_with_matching_hash_is_reported(self):
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / 'broken.docx'
            docx.write_bytes(b'not a zip file')
            export = {'docx_sha256': hashlib.sha256(docx.read_bytes()).hexdigest(),
                      'formula_manifest': []}
            check = runner.verify_formula_manifest(docx, {'formulas': []}, export)
            self.assertFalse(check['ok'])

    def test_legacy_export_reports_missing_manifest_not_changed_file(self):
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'old.docx'
            path.write_bytes(b'legacy')
            result = runner.verify_formula_manifest(path, {'formulas': []}, {})
            self.assertFalse(result['ok'])
            self.assertIn('manifest is missing', result['reason'].lower())

    def test_repeated_formula_references_have_distinct_verified_paths(self):
        from semantic.export import export_docx
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / 'output.docx'
            document = {'formulas': [{'id': 'f', 'latex': 'x', 'inline': True}],
                        'blocks': [{'type': 'paragraph', 'runs': [
                            {'type': 'math', 'formula_id': 'f'},
                            {'type': 'math', 'formula_id': 'f'}]}]}
            export = export_docx(document, docx)
            self.assertEqual(len(export['formula_manifest']), 2)
            self.assertTrue(runner.verify_formula_manifest(docx, document, export)['ok'])

    def test_manifest_rejects_wrong_occurrence_counts(self):
        from semantic.export import export_docx
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            docx = Path(tmp) / 'output.docx'
            document = {'formulas': [{'id': 'f', 'latex': 'x'}, {'id': 'g', 'latex': 'y'}],
                        'blocks': [{'type': 'formula', 'formula_id': 'f'},
                                   {'type': 'formula', 'formula_id': 'f'},
                                   {'type': 'formula', 'formula_id': 'g'}]}
            export = export_docx(document, docx)
            self.assertTrue(runner.verify_formula_manifest(docx, document, export)['ok'])
            export['formula_manifest'][1]['formula_id'] = 'g'
            self.assertFalse(runner.verify_formula_manifest(docx, document, export)['ok'])

    def test_subprocess_logs_cannot_fill_a_pipe_and_timeout_is_reported(self):
        runner = self.runner()
        with tempfile.TemporaryDirectory() as tmp:
            result = runner.run_conversion([sys.executable, '-c', "import sys;sys.stdout.write('x'*200000);sys.stderr.write('y'*200000)"], Path(tmp), 10)
            self.assertEqual(result['returncode'], 0)
            self.assertFalse(result['timed_out'])
            self.assertEqual(Path(result['stdout_log']).stat().st_size, 200000)
            result = runner.run_conversion([sys.executable, '-c', 'import time;time.sleep(10)'], Path(tmp), .1)
            self.assertTrue(result['timed_out'])
            self.assertLess(result['wall_seconds'], 5)
            self.assertEqual(result['gpu_memory']['scope'], 'whole_device_total_not_process_memory')

    def test_reuse_does_not_launch_conversion_and_labels_cached_time(self):
        runner = self.runner()
        import fitz
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / 'source.pdf'
            with fitz.open() as document:
                document.new_page()
                document.save(pdf)
            digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
            doc, truth = self.fixture()
            doc['source']['sha256'] = truth['source_sha256'] = digest
            for row in truth['formulas']:
                row['source_sha256'] = digest
            gt = root / 'truth.json'
            gt.write_text(json.dumps(truth), encoding='utf-8')
            output = root / 'out'
            output.mkdir()
            (output / 'converted.semantic.json').write_text(json.dumps(doc), encoding='utf-8')
            docx = output / 'converted.docx'
            with ZipFile(docx, 'w') as archive:
                # One display formula is an image fallback, so two non-image
                # fixture formulas require two native objects.
                archive.writestr('word/document.xml', '<w:document xmlns:w="urn:w" xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:oMath/><m:oMath/></w:document>')
            with patch.object(runner, 'run_conversion', side_effect=AssertionError('reuse started conversion')):
                code = runner.main(['--engine', 'paddle', '--pdf', str(pdf), '--ground-truth', str(gt), '--output-dir', str(output), '--reuse'])
            self.assertEqual(code, 0)
            report = json.loads((output / 'benchmark_report.json').read_text(encoding='utf-8'))
            self.assertTrue(report['conversion']['cached'])
            self.assertIsNone(report['conversion']['wall_seconds'])
            self.assertGreaterEqual(report['evaluation_seconds'], 0)
            self.assertEqual(report['metrics']['counts']['references'], 3)
            self.assertFalse(report['release_qualified'])
            self.assertEqual(report['pdf_sha256'], digest)
            self.assertIn('exact_commands', report)

    def test_reuse_requires_matching_docx_with_native_equations(self):
        runner = self.runner()
        import fitz
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / 'source.pdf'
            with fitz.open() as document:
                document.new_page()
                document.save(pdf)
            digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
            doc, truth = self.fixture()
            doc['source']['sha256'] = truth['source_sha256'] = digest
            for row in truth['formulas']:
                row['source_sha256'] = digest
            gt = root / 'truth.json'
            gt.write_text(json.dumps(truth), encoding='utf-8')
            output = root / 'out'
            output.mkdir()
            (output / 'converted.semantic.json').write_text(json.dumps(doc), encoding='utf-8')
            with patch.object(runner, 'run_conversion', side_effect=AssertionError('reuse started conversion')):
                code = runner.main(['--engine', 'paddle', '--pdf', str(pdf), '--ground-truth', str(gt), '--output-dir', str(output), '--reuse'])
            self.assertEqual(code, 1)
            report = json.loads((output / 'benchmark_report.json').read_text(encoding='utf-8'))
            self.assertEqual(report['status'], 'failed')
            self.assertIn('DOCX is missing', report['error'])


if __name__ == '__main__':
    unittest.main()
