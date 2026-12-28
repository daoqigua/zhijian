import importlib
import importlib.util
import unittest
import tempfile
from pathlib import Path


def quality(test):
    test.assertIsNotNone(importlib.util.find_spec('semantic.quality'), 'formula quality gate is required')
    return importlib.import_module('semantic.quality')


class QualityTests(unittest.TestCase):
    def test_syntax_is_not_correctness_and_models_do_not_self_accept(self):
        q = quality(self)
        formula = {'id': 'a', 'latex': r'\frac{x}{2}', 'status': 'accepted',
                   'candidates': [{'engine': 'a', 'latex': r'\frac{x}{2}'},
                                  {'engine': 'b', 'latex': r'\frac{x}{2}'}]}
        result = q.validate_formula(formula)
        self.assertEqual(result['status'], 'review')
        self.assertTrue(result['checks']['syntax_valid'])
        self.assertFalse(result['checks']['accuracy_proven'])

    def test_human_review_and_external_validation_are_distinct_evidence(self):
        q = quality(self)
        for evidence in ({'reviewed': True}, {'checks': {'independently_validated': True,
                                                       'validation_source': 'human gold comparison'}}):
            self.assertEqual(q.validate_formula({'latex': 'x', **evidence})['status'], 'accepted')
        self.assertEqual(q.validate_formula({'latex': 'x', 'checks': {'independently_validated': True}})['status'], 'review')

    def test_invalid_math_falls_back_without_deleting_meaningful_characters(self):
        q = quality(self)
        for latex in (r'\frac{x}{2', r'}x{', r'\begin{matrix}a\end{cases}',
                      r'\madeup{x}', '+++++++', 'unknown', r'\input{secrets}'):
            result = q.validate_formula({'latex': latex, 'reviewed': True})
            self.assertEqual(result['status'], 'image', latex)
            self.assertFalse(result['checks']['syntax_valid'], latex)
        latex = r'\begin{cases}α≤β & x\geq0\\−∞ & x<0\end{cases}'
        result = q.validate_formula({'latex': latex})
        self.assertEqual(result['latex'], latex)
        self.assertEqual(result['status'], 'review')

    def test_disagreement_remains_visible(self):
        result = quality(self).validate_formula({'latex': 'x+1', 'candidates': [
            {'engine': 'a', 'latex': 'x+1'}, {'engine': 'b', 'latex': 'x-1'}]})
        self.assertTrue(result['checks']['model_disagreement'])
        self.assertEqual(result['status'], 'review')

    def test_inverse_trig_commands_are_editable_math_not_fallback_images(self):
        result = quality(self).validate_formula({'latex': r'\arcsin x+\arccos y+\arctan z'})
        self.assertEqual(result['status'], 'review')
        self.assertTrue(result['checks']['syntax_valid'])

    def test_arg_min_is_valid_editable_math_not_a_fallback_image(self):
        latex = r'\theta^* = \arg\min_{\theta \in \mathcal{X}} \sum_{t=1}^T f_t(\theta)'
        result = quality(self).validate_formula({'latex': latex})
        self.assertEqual(result['status'], 'review')
        self.assertTrue(result['checks']['syntax_valid'])
        self.assertEqual(result['latex'], latex)

    def test_unreviewed_automatic_image_is_rechecked_after_syntax_support(self):
        latex = r'\Theta=\arg\min_{\Theta}\frac{1}{N}\sum_{i=1}^{N}\ell(x_i,\Theta)'
        result = quality(self).validate_formula({
            'latex': latex, 'status': 'image', 'reviewed': False,
            'checks': {'syntax_valid': False,
                       'syntax_errors': [r'Unknown or unsafe command: \arg']}})
        self.assertTrue(result['checks']['syntax_valid'])
        self.assertEqual(result['status'], 'review')

    def test_denominators_include_inline_display_and_image(self):
        result = quality(self).summarize({'formulas': [
            {'latex': 'x', 'inline': True, 'reviewed': True},
            {'latex': 'y', 'inline': False}, {'latex': '', 'inline': False}], 'quality': {}})
        self.assertEqual(result['counts'], {'total': 3, 'inline': 1, 'display': 2,
                                           'accepted': 1, 'review': 1, 'image': 1,
                                           'source_region_uncertain': 0})
        self.assertEqual(result['accepted_candidate_coverage'], 1 / 3)
        self.assertNotIn('editable_coverage', result)
        self.assertEqual(result['grade'], 'review')
        self.assertIsNone(result['accuracy'])

    def test_correct_editable_coverage_requires_real_export_evidence(self):
        q = quality(self)
        document = {'formulas': [{'latex': 'x', 'reviewed': True}], 'quality': {}}
        result = q.summarize(document)
        self.assertEqual(result['accepted_candidate_coverage'], 1.0)
        self.assertNotIn('correct_editable_coverage', result)

    def test_secondary_statistics_survive_repeated_summaries(self):
        q = quality(self)
        stats = {'requested': 3, 'returned': 2, 'failed': 1}
        document = {'formulas': [], 'quality': {'secondary': stats}}
        document['quality'] = q.summarize(document)
        self.assertEqual(document['quality']['secondary'], stats)
        self.assertEqual(q.summarize(document)['secondary'], stats)

    def test_narrow_source_region_is_visible_in_quality_report(self):
        q = quality(self)
        result = q.summarize({'formulas': [{'id': 'f', 'latex': 'x',
                                            'checks': {'source_region_uncertain': True}}],
                               'quality': {}})
        self.assertEqual(result['counts']['source_region_uncertain'], 1)
        self.assertTrue(any('source region' in warning.lower() for warning in result['warnings']))

    def test_unqualified_model_cannot_pass_even_after_human_review(self):
        q = quality(self)
        document = {'formulas': [{'latex': 'x', 'reviewed': True}], 'quality': {}}
        self.assertEqual(q.summarize(document)['grade'], 'review')
        document['quality']['model_qualified'] = True
        self.assertEqual(q.summarize(document)['grade'], 'review')
        document['quality']['qualification'] = {'held_out': True, 'correct_editable_coverage': .95,
                                               'auto_accept_precision': .99, 'evidence': 'gold-set.json',
                                               'evidence_verified': True, 'source_sha256': 'abc'}
        self.assertEqual(q.summarize(document)['grade'], 'review')
        document['quality'] = q.summarize(document)
        self.assertEqual(q.summarize(document)['grade'], 'review')

    def test_qualification_rejects_out_of_range_or_unverified_evidence(self):
        q = quality(self)
        base = {'held_out': True, 'evidence': 'gold.json', 'evidence_verified': True,
                'source_sha256': 'abc'}
        for coverage, precision in ((2.0, 4.0), (2.0, .99), (.95, 4.0), (1.5, .5), (-.1, .99)):
            evidence = dict(base, correct_editable_coverage=coverage, auto_accept_precision=precision)
            self.assertFalse(q.qualify_requirements(evidence))
        incomplete = dict(base, correct_editable_coverage=.95, auto_accept_precision=.99,
                          evidence_verified=False)
        self.assertFalse(q.qualify_requirements(incomplete))
        missing_hash = dict(base, correct_editable_coverage=.95, auto_accept_precision=.99)
        missing_hash.pop('source_sha256')
        self.assertFalse(q.qualify_requirements(missing_hash))

    def test_export_loss_cannot_pass_a_qualified_formula_gate(self):
        q = quality(self)
        document = {'formulas': [{'id': 'x', 'latex': 'x', 'reviewed': True}], 'quality': {
            'qualification': {'held_out': True, 'correct_editable_coverage': .95,
                              'auto_accept_precision': .99, 'evidence': 'gold.json',
                              'evidence_verified': True, 'source_sha256': 'abc'}},
                    'export': {'equations': {'image': 0, 'missing': 1}}}
        self.assertEqual(q.summarize(document)['grade'], 'failed')
        document['export']['equations'] = {'image': 1, 'missing': 0}
        self.assertEqual(q.summarize(document)['grade'], 'review')

    def test_stale_export_blocks_passed_grade(self):
        q = quality(self)
        document = {'formulas': [{'latex': 'x', 'reviewed': True}],
                    'quality': {'export_stale': True,
                                'qualification': {'held_out': True, 'correct_editable_coverage': .95,
                                                  'auto_accept_precision': .99, 'evidence': 'gold.json',
                                                  'evidence_verified': True, 'source_sha256': 'abc'}},
                    'export': {'equations': {'image': 0, 'missing': 0}}}
        self.assertEqual(q.summarize(document)['grade'], 'review')
        document['quality'] = q.summarize(document)
        self.assertTrue(document['quality']['export_stale'])
        self.assertTrue(q.summarize(document)['export_stale'])

    def test_preview_is_local_and_does_not_turn_compilation_into_acceptance(self):
        q = quality(self)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'preview.png'
            result = q.render_formula_preview({'latex': r'\frac{x}{2}'}, target)
            self.assertTrue(result['ok'])
            self.assertTrue(target.exists())
            self.assertFalse(result['accuracy_proven'])
        self.assertFalse(q.render_formula_preview({'latex': r'\madeup{x}'}, 'unused.png')['ok'])


if __name__ == '__main__':
    unittest.main()
