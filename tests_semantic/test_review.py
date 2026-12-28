import json
import tempfile
import unittest
from pathlib import Path

from semantic import review


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'out.semantic.json'
        self.doc = {'schema_version': 1, 'source': {}, 'blocks': [],
                    'formulas': [{'id': 'f-1', 'latex': 'x', 'crop': 'crop.png',
                                  'status': 'review', 'page': 0, 'inline': False}],
                    'quality': {}}
        self.path.write_text(json.dumps(self.doc), encoding='utf-8')

    def tearDown(self):
        self.tmp.cleanup()

    def test_confirmation_persists_explicit_review_and_retains_crop(self):
        result = review.review_formula(self.path, 'f-1', latex='x^2')
        self.assertTrue(result['formulas'][0]['reviewed'])
        self.assertEqual(result['formulas'][0]['crop'], 'crop.png')
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), result)

    def test_keep_image_is_explicit_and_does_not_discard_latex(self):
        result = review.review_formula(self.path, 'f-1', keep_image=True)
        self.assertEqual(result['formulas'][0]['status'], 'image')
        self.assertTrue(result['formulas'][0]['reviewed'])
        self.assertEqual(result['formulas'][0]['latex'], 'x')

    def test_image_formula_can_be_corrected_back_to_native_candidate(self):
        review.review_formula(self.path, 'f-1', keep_image=True)
        result = review.review_formula(self.path, 'f-1', latex='y^2')
        self.assertEqual(result['formulas'][0]['status'], 'accepted')

    def test_review_retains_current_word_native_count_until_reexport(self):
        self.doc['export'] = {'emitted_omml': 2}
        self.path.write_text(json.dumps(self.doc), encoding='utf-8')
        result = review.review_formula(self.path, 'f-1', latex='x')
        self.assertEqual(result['quality']['export']['native_formulas'], 2)
        self.assertTrue(result['quality']['export_stale'])

    def test_reject_invalid_edits_without_mutation(self):
        before = self.path.read_bytes()
        for fid, latex in [('missing', 'x'), ('../secret', 'x'), ('f-1', ''),
                           ('f-1', 'x' * 20001), ('f-1', r'\input{secret}'),
                           ('f-1', r'\frac{x')]:
            with self.subTest(fid=fid, latex=latex[:20]):
                with self.assertRaises(ValueError):
                    review.review_formula(self.path, fid, latex=latex)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
