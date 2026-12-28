import importlib
import importlib.util
import tempfile
import unittest
from pathlib import Path


def module(test, name):
    test.assertIsNotNone(importlib.util.find_spec(name), f'{name} is required')
    return importlib.import_module(name)


class TextMatchTests(unittest.TestCase):
    def test_contiguous_pdf_words_confirm_an_ordered_formula(self):
        text_match = module(self, 'semantic.text_match')
        result = text_match.match_latex(['g', 't', '2'], r'g_{t}^{2}')
        self.assertEqual(result['score'], 1)
        self.assertEqual(result['method'], 'exact-subseq')

    def test_small_symbol_formula_can_match_a_reordered_word_multiset(self):
        text_match = module(self, 'semantic.text_match')
        result = text_match.match_latex(['g2', 't'], r'g_{t}^{2}')
        self.assertEqual(result['score'], 1)
        self.assertEqual(result['method'], 'multiset')

    def test_similar_but_noncontiguous_formula_is_not_exact_evidence(self):
        text_match = module(self, 'semantic.text_match')
        result = text_match.match_latex(
            ['unrelated', 'x1', 'y2', 'z3', 'words'], r'x^2+y^2=z^2')
        self.assertLess(result['score'], 1)
        self.assertEqual(result['method'], 'fuzzy')

    def test_latex_ellipsis_commands_do_not_block_exact_text_evidence(self):
        text_match = module(self, 'semantic.text_match')
        result = text_match.match_latex(
            ['p(z1)...p(zk)'],
            r'p(z_{1})\ldots p(z_{k})',
        )
        self.assertEqual(result['score'], 1)
        self.assertEqual(result['method'], 'exact-subseq')


class AutoAcceptTests(unittest.TestCase):
    def test_exact_text_evidence_accepts_without_claiming_accuracy(self):
        quality = module(self, 'semantic.quality')
        result = quality.apply_auto_acceptance(
            {'latex': r'g_{t}^{2}', 'checks': {}},
            {'score': 1, 'method': 'exact-subseq'})
        self.assertEqual(result['status'], 'accepted')
        self.assertTrue(result['checks']['auto_accept_verified'])
        self.assertEqual(result['checks']['auto_accept_rule'],
                         'pdf_text_contiguous_v1')
        self.assertFalse(result['checks']['accuracy_proven'])

    def test_fuzzy_text_evidence_remains_for_review(self):
        quality = module(self, 'semantic.quality')
        result = quality.apply_auto_acceptance(
            {'latex': r'g_{t}^{2}', 'checks': {}},
            {'score': 1, 'method': 'fuzzy'})
        self.assertEqual(result['status'], 'review')
        self.assertFalse(result['checks']['auto_accept_verified'])

    def test_invalid_formula_cannot_be_auto_accepted(self):
        quality = module(self, 'semantic.quality')
        result = quality.apply_auto_acceptance(
            {'latex': r'\madeup{x}', 'checks': {}},
            {'score': 1, 'method': 'exact-subseq'})
        self.assertEqual(result['status'], 'image')
        self.assertFalse(result['checks']['auto_accept_verified'])

    def test_pipeline_uses_pdf_text_layer_and_leaves_absent_formula_for_review(self):
        pipeline = module(self, 'semantic.pipeline')
        import fitz
        with tempfile.TemporaryDirectory() as folder:
            pdf_path = Path(folder) / 'source.pdf'
            pdf = fitz.open()
            page = pdf.new_page()
            page.insert_text((72, 100), 'g t 2', fontsize=12)
            words = page.get_text('words')
            bbox = [min(w[0] for w in words), min(w[1] for w in words),
                    max(w[2] for w in words), max(w[3] for w in words)]
            pdf.save(pdf_path)
            pdf.close()
            document = {'formulas': [
                {'id': 'matched', 'page': 0, 'bbox': bbox,
                 'latex': r'g_{t}^{2}', 'status': 'review', 'checks': {}},
                {'id': 'absent', 'page': 0, 'bbox': [300, 300, 360, 320],
                 'latex': r'z^{9}', 'status': 'review', 'checks': {}},
            ]}
            summary = pipeline.apply_text_layer_auto_acceptance(document, pdf_path)
        self.assertEqual(summary, {'examined': 2, 'accepted': 1, 'review': 1})
        self.assertEqual(document['formulas'][0]['status'], 'accepted')
        self.assertEqual(document['formulas'][0]['checks']['text_layer_match']['method'],
                         'exact-subseq')
        self.assertEqual(document['formulas'][1]['status'], 'review')
        self.assertFalse(document['formulas'][1]['checks']['auto_accept_verified'])


if __name__ == '__main__':
    unittest.main()
