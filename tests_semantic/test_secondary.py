import tempfile
import unittest
import json
import sys
from unittest.mock import patch
from pathlib import Path


class SecondaryTests(unittest.TestCase):
    def test_equivalent_tex_layout_differences_do_not_create_disagreement(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            crop = Path(td) / 'formula.png'; crop.write_bytes(b'fixture')
            d = {'formulas': [
                {'id': 'a', 'latex': r'\left(\frac{1}{x}\right)^{\prime}.\qquad y\limits_{}^{}',
                 'crop': str(crop), 'crop_scope': 'formula'},
            ], 'quality': {}}
            compare_formulas(d, td, recognizer=lambda items: {
                'a': r'\Big(\frac{1}{x}\Big)\prime.\quad y'})
            self.assertFalse(d['formulas'][0]['checks']['model_disagreement'])

    def test_semantic_tex_difference_still_requires_review(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            crop = Path(td) / 'formula.png'; crop.write_bytes(b'fixture')
            d = {'formulas': [{'id': 'a', 'latex': r'\sqrt{x}',
                               'crop': str(crop), 'crop_scope': 'formula'}], 'quality': {}}
            compare_formulas(d, td, recognizer=lambda items: {'a': r'\overline{\sqrt{x}}'})
            self.assertTrue(d['formulas'][0]['checks']['model_disagreement'])

    def test_missing_candidate_is_reported_as_failure(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            doc = {'formulas': [{'id': 'a', 'latex': r'\sqrt{x}', 'crop': 'a.png'}], 'quality': {}}
            compare_formulas(doc, td, recognizer=lambda items: {})
            self.assertEqual(doc['quality']['secondary']['failed'], 1)
            self.assertIn('no result', doc['formulas'][0]['checks']['secondary_error'])
    def test_old_worker_results_are_not_used_when_worker_writes_nothing(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work/'secondary-results.json').write_text(json.dumps({'a': 'stale'}), encoding='utf-8')
            (work/'secondary-errors.json').write_text('{}', encoding='utf-8')
            doc = {'formulas': [{'id': 'a', 'latex': r'\sqrt{x}', 'crop': 'a.png'}], 'quality': {}}
            result = type('Result', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
            with patch.dict('os.environ', {'ZHIJIAN_FORMULA_PYTHON': sys.executable}), patch('semantic.secondary.subprocess.run', return_value=result):
                compare_formulas(doc, work)
            self.assertFalse(doc['formulas'][0].get('candidates'))
            self.assertTrue(doc['quality']['warnings'])

    def test_worker_timing_survives_quality_summary(self):
        from semantic.secondary import compare_formulas
        from semantic.quality import summarize
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            d = {'formulas': [{'id': 'a', 'latex': r'\sqrt{x}', 'crop': 'a.png'}], 'quality': {}}
            def run(*args, **kwargs):
                (work/'secondary-results.json').write_text(json.dumps({'a': 'x'}), encoding='utf-8')
                (work/'secondary-errors.json').write_text('{}', encoding='utf-8')
                (work/'secondary-timing.json').write_text(json.dumps({'batch_fallbacks': 1, 'recognition_seconds': 2.5}), encoding='utf-8')
                return type('Result', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
            with patch.dict('os.environ', {'ZHIJIAN_FORMULA_PYTHON': sys.executable}), patch('semantic.secondary.subprocess.run', side_effect=run):
                compare_formulas(d, work)
            self.assertEqual(summarize(d)['secondary']['timing']['batch_fallbacks'], 1)
    def test_only_complex_precise_regions_are_sent_and_disagreement_stays_review(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            crop=Path(td)/'formula.png';crop.write_bytes(b'fixture')
            formulas=[{'id':'a','latex':r'\frac{1}{x}','crop':str(crop),'crop_scope':'formula','status':'review'},
                      {'id':'b','latex':r'\frac{1}{x}','crop':str(crop),'crop_scope':'parent_block','status':'review'},
                      {'id':'c','latex':'x=1','crop':str(crop),'crop_scope':'formula','status':'review'}]
            d={'formulas':formulas,'quality':{}}
            calls=[]
            def recognizer(items):
                calls.extend(x['id'] for x in items)
                return {'a':r'\frac{2}{x}'}
            compare_formulas(d,td,recognizer=recognizer)
            self.assertEqual(calls,['a'])
            self.assertEqual(formulas[0]['latex'],r'\frac{1}{x}')
            self.assertEqual(formulas[0]['status'],'review')
            self.assertEqual(formulas[0]['candidates'][-1]['latex'],r'\frac{2}{x}')
            self.assertTrue(formulas[0]['checks']['model_disagreement'])

    def test_missing_optional_runtime_is_reported_without_claiming_verification(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            d={'formulas':[{'id':'a','latex':r'\sqrt{x}','crop_scope':'formula'}],'quality':{}}
            def unavailable(items):raise RuntimeError('weights missing')
            compare_formulas(d,td,recognizer=unavailable)
            self.assertIn('weights missing',' '.join(d['quality']['warnings']))
            self.assertFalse(d['formulas'][0].get('reviewed',False))

    def test_individual_candidate_failure_is_retained_without_aborting_batch(self):
        from semantic.secondary import compare_formulas
        with tempfile.TemporaryDirectory() as td:
            crop=Path(td)/'formula.png';crop.write_bytes(b'fixture')
            d={'formulas':[{'id':'a','latex':r'\sqrt{x}','crop':str(crop),'crop_scope':'formula','status':'review'},
                           {'id':'b','latex':r'\frac{1}{y}','crop':str(crop),'crop_scope':'formula','status':'review'}],
               'quality':{}}
            def recognizer(items):
                return {'a':r'\sqrt{x}'}, {'b':'recognizer crash'}
            compare_formulas(d,td,recognizer=recognizer)
            self.assertEqual(d['formulas'][0]['status'],'review')
            self.assertEqual(d['formulas'][0]['checks']['secondary_compared'],True)
            self.assertIn('recognizer crash',d['formulas'][1]['checks']['secondary_error'])
            self.assertEqual(d['quality']['secondary'],{'requested':2,'returned':1,'failed':1})


if __name__=='__main__':unittest.main()
