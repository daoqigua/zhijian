import csv
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from semantic import workbench


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.out = self.base / 'out.docx'
        self.out.write_bytes(b'OLD-DOCX')
        self.assets = self.out.with_suffix('.assets')
        self.assets.mkdir()
        self.source = self.assets / 'source.pdf'
        self.source.write_bytes(b'%PDF-test-source')
        self.crop = self.assets / 'f-1.png'
        self.crop.write_bytes(b'PNG-CROP')
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.ir = self.out.with_suffix('.semantic.json')
        self.document = {
            'schema_version': 1,
            'source': {'path': str(self.source), 'sha256': self.digest, 'pages': 1},
            'blocks': [{'id': 'b-1', 'type': 'formula', 'formula_id': 'f-1'}],
            'formulas': [{
                'id': 'f-1',
                'page': 0,
                'bbox': [10, 20, 80, 40],
                'inline': False,
                'crop': str(self.crop),
                'latex': r'\frac{x}{2}',
                'status': 'review',
                'reviewed': False,
                'confidence': 0.72,
                'candidates': [
                    {'engine': 'primary', 'latex': r'\frac{x}{2}'},
                    {'engine': 'secondary', 'latex': r'\frac{x}{3}'},
                ],
            }],
            'quality': {},
        }
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')

    def tearDown(self):
        self.tmp.cleanup()

    def action(self, status, **changes):
        payload = {
            'formula_id': 'f-1',
            'status': status,
            'reviewer': 'reviewer-a',
            'expected_revision': workbench.load(self.ir)['revision'],
        }
        payload.update(changes)
        return workbench.review_formula(self.ir, payload)

    def test_initialization_keeps_three_data_classes_separate_and_hash_bound(self):
        state = workbench.load(self.ir)
        root = workbench.workbench_dir(self.ir)
        self.assertEqual(state['source_sha256'], self.digest)
        self.assertTrue((root / 'workspace.json').is_file())
        self.assertTrue((root / 'official-truth.json').is_file())
        self.assertTrue((root / 'model-candidates.json').is_file())
        self.assertTrue((root / 'human-validation.json').is_file())
        official = json.loads((root / 'official-truth.json').read_text(encoding='utf-8'))
        model = json.loads((root / 'model-candidates.json').read_text(encoding='utf-8'))
        human = json.loads((root / 'human-validation.json').read_text(encoding='utf-8'))
        self.assertEqual(official['data_class'], 'official_truth')
        self.assertEqual(model['data_class'], 'model_candidates')
        self.assertEqual(human['data_class'], 'current_converter_human_validation')
        self.assertEqual(model['records'][0]['source_sha256'], self.digest)
        self.assertNotIn('crop', model['records'][0])
        self.assertEqual(human['records'][0]['source_image'], '.assets/f-1.png')
        self.assertEqual(
            human['records'][0]['source_image_sha256'],
            hashlib.sha256(b'PNG-CROP').hexdigest())
        self.assertNotIn(str(self.base), json.dumps(human))

    def test_review_statuses_rules_and_progress_are_explicit(self):
        self.action('human_approved', latex=r'\frac{x}{2}')
        with self.assertRaisesRegex(ValueError, '错误类型'):
            self.action('human_rejected', error_type='')
        state = self.action('human_rejected', error_type='符号错误')
        stats = workbench.progress(state)
        self.assertEqual(stats['total'], 1)
        self.assertEqual(stats['approved'], 0)
        self.assertEqual(stats['rejected'], 1)
        self.assertEqual(stats['reviewed'], 1)
        self.assertEqual(stats['pending'], 0)
        self.assertEqual(stats['completion_rate'], 100)
        state = self.action('human_corrected', latex=r'\frac{x}{4}')
        self.assertEqual(workbench.progress(state)['corrected'], 1)
        self.assertEqual(
            workbench.formula_record(state, 'f-1')['final_latex'],
            r'\frac{x}{4}',
        )

    def test_skip_and_unresolved_are_never_counted_as_correct(self):
        state = self.action('skipped')
        stats = workbench.progress(state)
        self.assertEqual(stats['reviewed'], 0)
        self.assertEqual(stats['pending'], 1)
        state = self.action('unresolved')
        stats = workbench.progress(state)
        self.assertEqual(stats['reviewed'], 1)
        self.assertEqual(stats['unresolved'], 1)
        self.assertEqual(stats['approved'], 0)
        self.assertEqual(stats['auto_accept_accuracy_eligible'], 0)

    def test_correction_never_returns_to_automatic_accuracy_denominator(self):
        self.action('human_corrected', latex=r'\frac{x}{4}')
        state = self.action('human_approved', latex=r'\frac{x}{4}')
        stats = workbench.progress(state)
        self.assertEqual(stats['approved'], 1)
        self.assertEqual(stats['auto_accept_accuracy_eligible'], 0)
        self.assertEqual(stats['auto_accept_accuracy_excluded'], 1)

    def test_undo_restores_previous_state_and_retains_audit_history(self):
        self.action('human_approved')
        revised = self.action('human_corrected', latex=r'\frac{x}{5}')
        self.assertGreaterEqual(len(workbench.formula_record(revised, 'f-1')['revision_history']), 2)
        restored = workbench.undo_formula(
            self.ir,
            'f-1',
            reviewer='reviewer-a',
            expected_revision=revised['revision'],
        )
        record = workbench.formula_record(restored, 'f-1')
        self.assertEqual(record['review_status'], 'human_approved')
        self.assertEqual(record['final_latex'], r'\frac{x}{2}')
        self.assertEqual(record['revision_history'][-1]['action'], 'undo')
        self.assertIn('undo', [row['action'] for row in record['revision_history']])
        document = json.loads(self.ir.read_text(encoding='utf-8'))
        self.assertEqual(
            document['formulas'][0]['human_review']['review_status'],
            'human_approved')
        self.assertEqual(document['formulas'][0]['latex'], r'\frac{x}{2}')

    def test_non_content_review_does_not_mark_word_stale(self):
        state = self.action('human_approved')
        document = json.loads(self.ir.read_text(encoding='utf-8'))
        self.assertFalse(state['exports']['stale'])
        self.assertFalse(document.get('quality', {}).get('export_stale', False))

    def test_undo_restores_previous_error_type(self):
        self.action('human_rejected', error_type='漏写指数')
        approved = self.action('human_approved')
        restored = workbench.undo_formula(
            self.ir,
            'f-1',
            reviewer='reviewer-a',
            expected_revision=approved['revision'],
        )
        record = workbench.formula_record(restored, 'f-1')
        self.assertEqual(record['review_status'], 'human_rejected')
        self.assertEqual(record['error_type'], '漏写指数')
        self.assertEqual(record['revision_history'][-1]['action'], 'undo')

    def test_stale_workspace_revision_is_rejected(self):
        initial = workbench.load(self.ir)
        workbench.review_formula(self.ir, {
            'formula_id': 'f-1',
            'status': 'human_approved',
            'reviewer': 'reviewer-a',
            'expected_revision': initial['revision'],
        })
        with self.assertRaisesRegex(workbench.ConflictError, '刷新'):
            workbench.review_formula(self.ir, {
                'formula_id': 'f-1',
                'status': 'human_rejected',
                'reviewer': 'reviewer-b',
                'error_type': '识别错误',
                'expected_revision': initial['revision'],
            })

    def test_correction_updates_ir_marks_export_stale_and_snapshots_old_word(self):
        state = self.action('human_corrected', latex=r'\frac{x}{4}')
        document = json.loads(self.ir.read_text(encoding='utf-8'))
        self.assertEqual(document['formulas'][0]['latex'], r'\frac{x}{4}')
        self.assertTrue(document['quality']['export_stale'])
        self.assertEqual(state['exports']['stale'], True)
        versions = workbench.workbench_dir(self.ir) / 'versions'
        self.assertTrue(list(versions.glob('*-before.docx')))
        self.assertTrue(list(versions.glob('*-before.semantic.json')))

    def test_full_page_blind_record_reveals_model_boxes_only_after_lock(self):
        before = workbench.page_review(self.ir, 0)
        self.assertFalse(before['first_pass_locked'])
        self.assertNotIn('model_formulas', before)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': before['revision'],
            'boxes': [{'bbox': [10, 20, 80, 40], 'formula_type': 'display'}],
            'page_fully_swept': True,
        })
        page = workbench.page_review(self.ir, 0, state_revision=state['revision'])
        self.assertTrue(page['first_pass_locked'])
        self.assertTrue(page['model_information_shown'])
        self.assertEqual(page['model_formulas'][0]['formula_id'], 'f-1')
        self.assertEqual(page['missed_detection_tokens'], [])
        self.assertEqual(page['unmatched_model_ids'], [])

    def test_blind_page_keeps_missed_detection_separate_from_content_review(self):
        state = workbench.load(self.ir)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{
                'token': 'blind-elsewhere',
                'bbox': [200, 300, 300, 340],
                'formula_type': 'display',
            }],
            'page_fully_swept': True,
        })
        page = workbench.page_review(self.ir, 0, state_revision=state['revision'])
        self.assertEqual(page['missed_detection_tokens'], ['blind-elsewhere'])
        self.assertEqual(page['missed_detection_count'], 1)
        self.assertEqual(page['unmatched_model_ids'], ['f-1'])
        self.assertEqual(page['unreviewed_model_ids'], ['f-1'])
        self.assertEqual(page['recognition_error_count'], 0)

    def test_blind_page_uses_overlap_not_exact_bbox_centers(self):
        state = workbench.load(self.ir)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{'bbox': [8, 18, 82, 42], 'formula_type': 'display'}],
            'page_fully_swept': True,
        })
        page = workbench.page_review(self.ir, 0, state_revision=state['revision'])
        self.assertEqual(page['missed_detection_tokens'], [])

    def test_comparison_records_false_detection_separately_and_validates_page_ids(self):
        state = workbench.load(self.ir)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{
                'token': 'blind-elsewhere',
                'bbox': [200, 300, 300, 340],
                'formula_type': 'display',
            }],
            'page_fully_swept': True,
        })
        with self.assertRaisesRegex(ValueError, '当前页'):
            workbench.review_page(self.ir, 0, {
                'phase': 'comparison',
                'reviewer': 'reviewer-a',
                'expected_revision': state['revision'],
                'false_detection_ids': ['f-unknown'],
            })
        state = workbench.review_page(self.ir, 0, {
            'phase': 'comparison',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'false_detection_ids': ['f-1'],
        })
        page = workbench.page_review(self.ir, 0, state_revision=state['revision'])
        self.assertTrue(page['comparison_reviewed'])
        self.assertEqual(page['missed_detection_tokens'], ['blind-elsewhere'])
        self.assertEqual(page['missed_detection_count'], 1)
        self.assertEqual(page['false_detection_ids'], ['f-1'])
        self.assertEqual(page['false_detection_count'], 1)
        self.assertEqual(page['unreviewed_model_ids'], [])
        self.assertEqual(page['recognition_error_count'], 0)
        detection = workbench.detection_summary(state)
        self.assertEqual(detection['pages_comparison_complete'], 1)
        self.assertEqual(detection['matched_model_count'], 0)
        self.assertEqual(detection['missed_formula_count'], 1)
        self.assertEqual(detection['false_detection_count'], 1)
        self.assertEqual(detection['precision'], 0)
        self.assertEqual(detection['recall'], 0)
        self.assertTrue(detection['metric_ready'])

    def test_false_detection_cannot_contradict_matching_blind_box(self):
        state = workbench.load(self.ir)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{'token': 'blind-true', 'bbox': [10, 20, 80, 40]}],
            'page_fully_swept': True,
        })
        with self.assertRaisesRegex(ValueError, '未与首轮公式框重叠'):
            workbench.review_page(self.ir, 0, {
                'phase': 'comparison',
                'reviewer': 'reviewer-a',
                'expected_revision': state['revision'],
                'false_detection_ids': ['f-1'],
            })

    def test_unmatched_model_can_be_accepted_or_rejected_but_not_both(self):
        self.document['formulas'].append({
            'id': 'f-2',
            'page': 0,
            'bbox': [100, 100, 180, 125],
            'inline': False,
            'latex': r'\sqrt{x}',
            'status': 'review',
            'candidates': [{'engine': 'primary', 'latex': r'\sqrt{x}'}],
        })
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        state = workbench.load(self.ir)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{
                'token': 'blind-elsewhere',
                'bbox': [200, 300, 300, 340],
            }],
            'page_fully_swept': True,
        })
        with self.assertRaisesRegex(ValueError, '同时'):
            workbench.review_page(self.ir, 0, {
                'phase': 'comparison',
                'reviewer': 'reviewer-a',
                'expected_revision': state['revision'],
                'accepted_unmatched_model_ids': ['f-1'],
                'false_detection_ids': ['f-1'],
            })
        state = workbench.review_page(self.ir, 0, {
            'phase': 'comparison',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'accepted_unmatched_model_ids': ['f-1'],
            'false_detection_ids': ['f-2'],
        })
        page = workbench.page_review(self.ir, 0, state_revision=state['revision'])
        self.assertEqual(page['accepted_unmatched_model_ids'], ['f-1'])
        self.assertEqual(page['false_detection_ids'], ['f-2'])
        self.assertEqual(page['matched_model_ids'], ['f-1'])
        self.assertEqual(page['unreviewed_model_ids'], [])
        detection = workbench.detection_summary(state)
        self.assertEqual(detection['matched_model_count'], 1)
        self.assertEqual(detection['missed_formula_count'], 1)
        self.assertEqual(detection['false_detection_count'], 1)
        self.assertEqual(detection['precision'], .5)
        self.assertEqual(detection['recall'], .5)
        self.assertTrue(detection['metric_ready'])
        self.assertTrue(detection['recall_ready'])

    def test_unreviewed_unmatched_model_blocks_detection_metrics(self):
        state = workbench.load(self.ir)
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{
                'token': 'blind-elsewhere',
                'bbox': [200, 300, 300, 340],
            }],
            'page_fully_swept': True,
        })
        state = workbench.review_page(self.ir, 0, {
            'phase': 'comparison',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
        })
        detection = workbench.detection_summary(state)
        self.assertEqual(detection['unreviewed_model_count'], 1)
        self.assertFalse(detection['metric_ready'])
        self.assertFalse(detection['recall_ready'])

    def test_export_completion_clears_stale_and_snapshots_exported_versions(self):
        state = self.action('human_corrected', latex=r'\frac{x}{4}')
        exported = workbench.mark_exported(
            self.ir, expected_revision=state['revision'],
            omath=1, out_name='out.docx')
        self.assertFalse(exported['exports']['stale'])
        versions = workbench.workbench_dir(self.ir) / 'versions'
        self.assertTrue(list(versions.glob('*-after.docx')))
        self.assertTrue(list(versions.glob('*-after.semantic.json')))

    def test_export_reports_detection_only_after_complete_page_review(self):
        state = workbench.load(self.ir)
        self.assertFalse(workbench.detection_summary(state)['recall_ready'])
        state = workbench.review_page(self.ir, 0, {
            'phase': 'blind',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'boxes': [{'token': 'blind-true', 'bbox': [10, 20, 80, 40]}],
            'page_fully_swept': True,
        })
        self.assertFalse(workbench.detection_summary(state)['metric_ready'])
        state = workbench.review_page(self.ir, 0, {
            'phase': 'comparison',
            'reviewer': 'reviewer-a',
            'expected_revision': state['revision'],
            'false_detection_ids': [],
        })
        detection = workbench.detection_summary(state)
        self.assertEqual(detection['pages_comparison_complete'], 1)
        self.assertEqual(detection['matched_model_count'], 1)
        self.assertEqual(detection['precision'], 1)
        self.assertEqual(detection['recall'], 1)
        self.assertEqual(detection['f1'], 1)
        self.assertTrue(detection['metric_ready'])
        self.assertEqual(workbench.export_json(state)['detection']['f1'], 1)

    def test_exports_include_source_hash_and_never_mix_data_classes(self):
        state = self.action('human_rejected', error_type='漏写指数')
        payload = workbench.export_json(state)
        self.assertEqual(payload['source_sha256'], self.digest)
        self.assertIn('official_truth', payload['datasets'])
        self.assertIn('model_candidates', payload['datasets'])
        self.assertIn('current_converter_human_validation', payload['datasets'])
        rows = list(csv.DictReader(io.StringIO(workbench.export_csv(state))))
        self.assertEqual(rows[0]['source_sha256'], self.digest)
        self.assertEqual(rows[0]['source_image'], '.assets/f-1.png')
        self.assertEqual(
            rows[0]['source_image_sha256'],
            hashlib.sha256(b'PNG-CROP').hexdigest())
        self.assertEqual(rows[0]['review_status'], 'human_rejected')
        progress = workbench.export_progress(state)
        self.assertEqual(progress['reviewed'], 1)
        errors = workbench.export_errors(state)
        self.assertEqual(errors['records'][0]['error_type'], '漏写指数')
        corrections = workbench.export_corrections(state)
        self.assertEqual(corrections['records'], [])

    def test_source_hash_change_blocks_workspace_access(self):
        workbench.load(self.ir)
        self.source.write_bytes(b'%PDF-different')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            workbench.load(self.ir)


if __name__ == '__main__':
    unittest.main()
