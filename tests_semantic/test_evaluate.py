import importlib
import unittest


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.e = importlib.import_module('semantic.evaluate')

    def document(self):
        return {'source': {'sha256': 'abc'}, 'formulas': [
            {'id': 'f1', 'latex': 'x', 'status': 'accepted', 'inline': True},
            {'id': 'f2', 'latex': 'wrong', 'status': 'image', 'inline': False}]}

    def annotations(self):
        return {'formulas': [
            {'source_sha256': 'abc', 'formula_id': 'f1', 'latex': 'x', 'recognition_correct': True, 'export_editable': True, 'export_correct': True},
            {'source_sha256': 'abc', 'formula_id': 'f2', 'latex': 'y', 'recognition_correct': False, 'export_editable': False, 'export_correct': False},
            {'source_sha256': 'abc', 'formula_id': 'f3', 'latex': 'z', 'recognition_correct': False, 'export_editable': False, 'export_correct': False}]}

    def test_missing_detections_and_image_fallback_stay_in_denominator(self):
        report = self.e.evaluate_documents(self.document(), self.annotations(), held_out=True)
        self.assertEqual(report['counts']['annotated'], 3)
        self.assertEqual(report['detection']['matched'], 2)
        self.assertEqual(report['detection']['missing'], 1)
        self.assertAlmostEqual(report['detection']['recall'], 2/3)
        self.assertAlmostEqual(report['recognition']['correct_coverage'], 1/3)
        self.assertAlmostEqual(report['export']['correct_editable_coverage'], 1/3)
        self.assertEqual(report['counts']['image'], 1)
        self.assertFalse(report['release_qualified'])

    def test_recognition_accuracy_is_separate_from_image_fallback(self):
        doc = self.document()
        doc['formulas'][0]['status'] = 'image'
        annotations = {'formulas': [{'source_sha256': 'abc', 'formula_id': 'f1', 'latex': 'x',
                                     'recognition_correct': True, 'export_editable': False,
                                     'export_correct': False}]}
        report = self.e.evaluate_documents(doc, annotations, held_out=True)
        self.assertEqual(report['recognition']['correct'], 1)
        self.assertEqual(report['recognition']['incorrect'], 0)
        self.assertEqual(report['export']['correct_editable'], 0)
        self.assertFalse(report['release_qualified'])
        self.assertEqual(report['combined_scored']['recognition']['incorrect'], 1)
        self.assertFalse(report['combined_scored'].get('release_qualified', False))

    def test_exact_latex_is_diagnostic_not_proof(self):
        annotations = {'formulas': [{'source_sha256': 'abc', 'formula_id': 'f1', 'latex': 'x'}]}
        doc = self.document(); doc['formulas'] = doc['formulas'][:1]
        report = self.e.evaluate_documents(doc, annotations, held_out=True)
        self.assertEqual(report['recognition']['exact_match'], 1)
        self.assertEqual(report['recognition']['unresolved'], 1)
        self.assertIsNone(report['recognition']['auto_accepted_precision'])
        self.assertFalse(report['release_qualified'])

    def test_join_uses_source_and_id_one_to_one(self):
        other = self.document(); other['source']['sha256'] = 'different'
        r = self.e.evaluate_documents(other, self.annotations(), held_out=True)
        self.assertEqual(r['detection']['matched'], 0)
        self.assertEqual(r['detection']['spurious'], 2)
        doc = self.document(); doc['formulas'].append(dict(doc['formulas'][0]))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.e.evaluate_documents(doc, self.annotations())

    def test_annotations_are_never_inferred_from_model_agreement(self):
        r = self.e.evaluate_documents(self.document(), None)
        self.assertFalse(r['release_qualified'])
        self.assertIsNone(r['recognition']['correct_coverage'])
        self.assertTrue(r['warnings'])

    def test_spurious_accepted_formula_lowers_precision(self):
        doc = self.document()
        doc['formulas'][1].update(status='accepted', id='spurious')
        gt = self.annotations(); gt['formulas'] = gt['formulas'][:1]
        r = self.e.evaluate_documents(doc, gt, held_out=True)
        self.assertEqual(r['recognition']['auto_accepted_precision'], .5)
        self.assertFalse(r['release_qualified'])

    def test_duplicate_annotations_rejected_and_reviewed_acceptances_excluded(self):
        gt = self.annotations(); gt['formulas'].append(dict(gt['formulas'][0]))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.e.evaluate_documents(self.document(), gt)
        doc = self.document(); doc['formulas'][0]['reviewed'] = True
        r = self.e.evaluate_documents(doc, self.annotations(), held_out=True)
        self.assertEqual(r['counts']['auto_accepted'], 0)
        self.assertIsNone(r['recognition']['auto_accepted_precision'])

    def test_release_requires_heldout_and_complete_human_export_adjudication(self):
        doc = self.document(); doc['formulas'] = doc['formulas'][:1]
        gt = self.annotations(); gt['formulas'] = gt['formulas'][:1]
        self.assertFalse(self.e.evaluate_documents(doc, gt, held_out=False)['release_qualified'])
        self.assertTrue(self.e.evaluate_documents(doc, gt, held_out=True)['release_qualified'])
        del gt['formulas'][0]['export_correct']
        self.assertFalse(self.e.evaluate_documents(doc, gt, held_out=True)['release_qualified'])

    def test_human_corrections_do_not_qualify_unassisted_model(self):
        doc = {'source': {'sha256': 'abc'}, 'formulas': []}
        gt = {'formulas': []}
        for i in range(100):
            doc['formulas'].append({'id': f'f{i}', 'latex': 'x', 'status': 'accepted', 'reviewed': i > 0})
            gt['formulas'].append({'source_sha256': 'abc', 'formula_id': f'f{i}', 'latex': 'x',
                                   'recognition_correct': True, 'export_editable': True, 'export_correct': True})
        report = self.e.evaluate_documents(doc, gt, held_out=True)
        self.assertFalse(report['release_qualified'])
        self.assertEqual(report['recognition']['correct_coverage'], .01)
        self.assertEqual(report['export']['correct_editable_coverage'], .01)
        self.assertEqual(report['assisted']['export']['correct_editable_coverage'], 1)
        self.assertEqual(report['counts']['reviewed'], 99)

    def test_combined_scored_stays_diagnostic_and_outside_release_gate(self):
        doc = self.document(); doc['formulas'] = doc['formulas'][:1]
        gt = self.annotations(); gt['formulas'] = gt['formulas'][:1]
        report = self.e.evaluate_documents(doc, gt, held_out=True)
        self.assertTrue(report['release_qualified'])
        self.assertIsNone(report['combined_scored'].get('release_qualified'))
        self.assertEqual(report['combined_scored']['recognition']['correct'], 1)


if __name__ == '__main__':
    unittest.main()
