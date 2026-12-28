"""Regression tests for provenance conflicts and first-pass completion."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

import fitz

from semantic import blind_queue, pipeline, provenance
from dataset.scripts import audit_human_review_progress as audit
from dataset.scripts.unlock_blind_second_pass import _first_pass_errors


def text(value):
    return {'type': 'text', 'text': value}


def math(key):
    return {'type': 'math', 'formula_id': key}


class SourceSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'input.pdf'
        with fitz.open() as pdf:
            for line in ['Some introductory prose and long context alpha x+1 y-2 beta and surrounding text ends here',
                         'gamma y-2 delta    alpha x+1 beta    epsilon z+3 theta']:
                pdf.new_page(width=640, height=400).insert_text((50, 100), line, fontsize=12)
            pdf.save(self.path)
        self.box = [40, 76, 600, 111]

    def doc(self, runs, values, page=0):
        return {'formulas': [{'id': k, 'inline': True, 'page': page, 'bbox': self.box[:],
                              'crop_scope': 'parent_block', 'checks': {}, 'latex': v, 'status': 'review'}
                             for k, v in values.items()],
                'blocks': [{'type': 'paragraph', 'page': page, 'bbox': self.box[:], 'runs': runs}],
                'quality': {'warnings': []}}

    def assert_blocked(self, doc):
        result = provenance.refine_inline_regions(doc, self.path)
        for f in result['formulas']:
            self.assertEqual(f['bbox'], self.box)
            self.assertEqual(f['crop_scope'], 'parent_block')
            self.assertFalse(f['checks']['source_region_localized'])
            self.assertIn(f['checks']['source_region_warning'], result['quality']['warnings'])
        snapshot = copy.deepcopy(result)
        self.assertEqual(provenance.refine_inline_regions(result, self.path), snapshot)

    def test_repeated_reference_does_not_use_text_fallback(self):
        self.assert_blocked(self.doc([math('a'), text(' and '), math('a')], {'a': 'x+1'}))

    def test_mismatched_page_never_exports_wrong_page_crop(self):
        doc = self.doc([math('a')], {'a': 'x+1'})
        doc['blocks'][0]['page'] = 1
        self.assert_blocked(copy.deepcopy(doc))
        with self.assertRaisesRegex(ValueError, '页'):
            pipeline.prepare_document(doc, self.path, self.root / 'assets')
        self.assertFalse(list((self.root / 'assets').glob('*.png')))

    def test_duplicate_fallback_does_not_claim_one_occurrence_twice(self):
        self.assert_blocked(self.doc([math('a'), math('b')], {'a': 'x+1', 'b': 'x+1'}))

    def test_distinct_neighbors_still_get_distinct_pngs(self):
        doc = self.doc([math('a'), math('b')], {'a': 'x+1', 'b': 'y-2'})
        a, b = pipeline.prepare_document(doc, self.path, self.root / 'assets')['formulas']
        self.assertEqual([a['crop_scope'], b['crop_scope']], ['formula', 'formula'])
        self.assertNotEqual(Path(a['crop']).read_bytes(), Path(b['crop']).read_bytes())

    def test_fallback_respects_already_claimed_anchor(self):
        doc = self.doc([text('alpha '), math('a'), text(' y-2 beta'), math('b')],
                       {'a': 'x+1', 'b': 'x+1'})
        a, b = provenance.refine_inline_regions(doc, self.path)['formulas']
        self.assertEqual(a['crop_scope'], 'formula')
        self.assertEqual(b['crop_scope'], 'parent_block')
        self.assertIn(b['checks']['source_region_warning'], doc['quality']['warnings'])

    def test_only_inverted_pair_backs_off(self):
        runs = [text('alpha '), math('a'), text(' beta'), text('gamma '), math('b'),
                text(' delta'), text('epsilon '), math('c'), text(' theta')]
        doc = self.doc(runs, {'a': 'x+1', 'b': 'y-2', 'c': 'z+3'}, page=1)
        a, b, c = provenance.refine_inline_regions(doc, self.path)['formulas']
        self.assertEqual([a['crop_scope'], b['crop_scope'], c['crop_scope']],
                         ['parent_block', 'parent_block', 'formula'])
        self.assertEqual(len(doc['quality']['warnings']), 2)
        with fitz.open(self.path) as pdf:
            self.assertTrue(fitz.Rect(c['bbox']).contains(pdf[1].search_for('z+3')[0]))
        snapshot = copy.deepcopy(doc)
        self.assertEqual(provenance.refine_inline_regions(doc, self.path), snapshot)


class ProgressWriteTests(unittest.TestCase):
    @unittest.skipUnless(__import__('os').name == 'nt', 'Windows sharing semantics')
    def test_short_lived_progress_reader_does_not_abort_conversion(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'job.progress.json'
            pipeline.atomic_json(path, {'done': 1})
            with path.open('rb') as reader:
                release = threading.Timer(.04, reader.close)
                release.start()
                try:
                    pipeline.atomic_json(path, {'done': 2})
                finally:
                    release.join()
            self.assertEqual(json.loads(path.read_text('utf-8')), {'done': 2})
            self.assertFalse(list(path.parent.glob('*.tmp')))

    def test_persistent_denial_preserves_old_file_and_fails(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('job.progress.json', 'job.semantic.json'):
                path = Path(tmp) / name
                pipeline.atomic_json(path, {'done': 1})
                error = PermissionError('access denied')
                error.winerror = 5
                with patch.object(pipeline.os, 'replace', side_effect=error) as replace:
                    with self.assertRaises(PermissionError):
                        pipeline.atomic_json(path, {'done': 2})
                if name.endswith('.semantic.json'):
                    self.assertEqual(replace.call_count, 1)
                self.assertEqual(json.loads(path.read_text('utf-8')), {'done': 1})
                self.assertFalse(list(path.parent.glob('*.tmp')))


class ReviewProgressTests(unittest.TestCase):
    def test_unable_is_saved_but_requires_follow_up_until_corrected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'queue.json'
            row = dict(review_id='CONTENT-0001', document_id='DOC', page=0, source_sha256='a'*64,
                       blind_crop='1.png', reviewed=False, source_reading=None, formula_type=None)
            path.write_text(json.dumps({'pass': 'blind_first', 'candidate_blind': True,
                'model_latex_included': False, 'model_status_included': False,
                'prediction_candidates_used': False, 'second_pass_locked_until_first_pass_recorded': True,
                'rows': [row]}), encoding='utf-8')
            store = blind_queue.Store(path)
            body = dict(action='unable', reviewer='reader', review_basis='checked source',
                        expected_revision=store.list()['revision'])
            saved = store.save(row['review_id'], body)
            self.assertTrue(saved['row']['reviewed'])
            self.assertFalse(saved['row']['first_pass_ready'])
            self.assertEqual(saved['summary']['first_pass_ready'], 0)
            self.assertEqual(saved['summary']['needs_follow_up'], 1)
            self.assertTrue(_first_pass_errors(saved['row']))
            self.assertFalse(audit._review_state(saved['row'], complete_field=None))
            body.update(action='modify', source_reading='x+1', formula_type='inline',
                        boundary_decision='complete', expected_revision=saved['revision'])
            fixed = store.save(row['review_id'], body)
            self.assertTrue(fixed['row']['first_pass_ready'])
            self.assertEqual(fixed['summary']['first_pass_ready'], 1)
            self.assertEqual(fixed['summary']['needs_follow_up'], 0)
            self.assertEqual(_first_pass_errors(fixed['row']), [])
            self.assertTrue(audit._review_state(fixed['row'], complete_field=None))
            self.assertEqual(store.list()['summary'], fixed['summary'])
