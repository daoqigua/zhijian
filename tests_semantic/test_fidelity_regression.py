"""Guard against false formula matches and silent scan/page loss."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

from semantic import engines, pipeline, provenance, quality, text_match


class EvidenceTests(unittest.TestCase):
    def test_auto_accept_denies_a_disagreeing_formula_model(self):
        candidate = {'latex': 'x^1', 'candidates': [{'latex': 'x_1'}], 'status': 'accepted',
                     'checks': {'auto_accept_verified': True,
                                'auto_accept_rule': 'pdf_text_contiguous_v1'}}
        verdict = quality.apply_auto_acceptance(candidate,
                    text_match.match_latex(['x1'], 'x^1'))
        self.assertEqual(verdict['status'], 'review')
        self.assertFalse(verdict['checks']['auto_accept_verified'])

    def test_weak_symbol_matches_never_auto_accept(self):
        for source, latex in [('x+1', 'x-1'), ('x=10', 'x=1'), ('a-b', 'b-a'),
                              ('ab=cd', 'ab>cd'), ('x=1', 'x+1'), ('2.5', '25'),
                              ('a+b=c', 'a=b+c'), ('a+1', 'A+1'), ('x', 'x!'),
                              ('x≤1', 'x<1'), ('a*b', 'a/b'), ('g2 t', 'g_{t}^{2}'),
                              ('x=1', 'x'), ('x+1', 'x+1+'), ('xx', 'x')]:
            with self.subTest(source=source, latex=latex):
                match = text_match.match_latex(source.split(), latex)
                result = quality.apply_auto_acceptance({'latex': latex, 'checks': {}}, match)
                self.assertFalse(result['checks']['auto_accept_verified'])
                self.assertNotEqual(result['status'], 'accepted')

    def test_unambiguous_equivalents_still_accepted(self):
        for source, latex in [('x − 1', 'x-1'), ('x=10', 'x=10'), ('p(z1)...p(zk)', r'p(z_{1})\ldots p(z_{k})'),
                              ('x≤1', r'x\leq 1'), ('x + 1', 'x+1')]:
            with self.subTest(source=source):
                match = text_match.match_latex(source.split(), latex)
                verdict = quality.apply_auto_acceptance({'latex': latex, 'checks': {}}, match)
                self.assertEqual(verdict['status'], 'accepted')
                self.assertFalse(verdict['checks']['accuracy_proven'])

    def test_uncertain_parent_crop_never_auto_accepted(self):
        for checks in [{'source_region_localized': False}, {'source_region_uncertain': True}]:
            verdict = quality.apply_auto_acceptance({'latex': 'x+1', 'checks': checks},
                                                    text_match.match_latex(['x+1'], 'x+1'))
            self.assertEqual(verdict['status'], 'review')


class PageSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'sample.pdf'
        with fitz.open() as doc:
            doc.new_page(width=400, height=400).insert_text((22, 80), 'left x+1 right   next y-2 after')
            raster = doc[0].get_pixmap().tobytes('png')
            scanned = doc.new_page(width=400, height=400)
            scanned.insert_image(scanned.rect, stream=raster)
            doc.new_page(width=400, height=400)
            doc.save(self.source)

    def result(self, index, *labels):
        return {'page_index': index, 'width': 400, 'height': 400,
                'parsing_res_list': [{'block_label': kind, 'block_content': text,
                                      'block_bbox': [x, 60, x+70, 90]}
                                     for kind, text, x in labels]}

    def test_ocr_results_preserve_page_order_without_reordering_columns(self):
        source = Path('artifacts/matrix/resnet_en_2col.assets/source.pdf')
        raw_dir = source.parent
        self.assertTrue(source.is_file())
        data = [__import__('json').loads(p.read_text('utf-8-sig'))
                for p in sorted(raw_dir.glob('paddle-page-*.json'))]
        with tempfile.TemporaryDirectory() as tmp:
            normal = engines.normalize_paddle(data, source, Path(tmp))
            shuffled = engines.normalize_paddle(data[::-1], source, Path(tmp))
        self.assertEqual(shuffled['blocks'], normal['blocks'])
        self.assertEqual([b['page'] for b in normal['blocks']],
                         sorted(b['page'] for b in normal['blocks']))

    def test_out_of_order_results_keep_page_and_intra_page_order(self):
        data = [self.result(2), self.result(1, ('text', 'page two', 10)),
                self.result(0, ('text', 'right first', 220), ('text', 'left next', 12))]
        doc = engines.normalize_paddle(data, self.source, self.root)
        self.assertEqual([b['text'] for b in doc['blocks']], ['right first', 'left next', 'page two'])

    def test_empty_ocr_retains_visible_scan_but_not_blank_sheet(self):
        for content in [[], [('header', 'title only', 25)], [('text', '   ', 24)]]:
            with self.subTest(content=content):
                data = [self.result(0, ('text', 'left', 20)), self.result(1, *content), self.result(2)]
                doc = engines.normalize_paddle(data, self.source, self.root)
                self.assertEqual([b['page'] for b in doc['blocks']], [0, 1])
                image = doc['blocks'][1]
                self.assertEqual(image['type'], 'figure')
                self.assertEqual(image['bbox'], [0, 0, 400, 400])
                self.assertLess(min(fitz.Pixmap(image['image']).samples), 200)
                self.assertTrue(any('OCR' in s and '2' in s for s in doc['quality']['warnings']))

    def test_missing_page_record_is_not_an_empty_result(self):
        with self.assertRaises(engines.EngineOutputError):
            engines.normalize_paddle([self.result(0, ('text', 'left', 20)), self.result(2)],
                                     self.source, self.root)

    def test_anchor_text_extraction_is_reused_per_page(self):
        runs = [{'type': 'text', 'text': 'left '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' right   next '}, {'type': 'math', 'formula_id': 'b'},
                {'type': 'text', 'text': ' after'}]
        box = [10, 45, 330, 110]
        doc = {'blocks': [{'type': 'paragraph', 'page': 0, 'runs': runs, 'bbox': box}],
               'formulas': [{'id': i, 'inline': True, 'page': 0, 'bbox': box[:], 'crop_scope': 'parent_block',
                             'latex': expr, 'checks': {}} for i, expr in [('a', 'x+1'), ('b', 'y-2')]]}
        original = fitz.Page.get_textpage
        full = []
        def count(page, *args, **kwargs):
            if not args and kwargs.get('clip') is None:
                full.append(page.number)
            return original(page, *args, **kwargs)
        with patch.object(fitz.Page, 'get_textpage', count):
            provenance.refine_inline_regions(doc, self.source)
        self.assertEqual([f['crop_scope'] for f in doc['formulas']], ['formula', 'formula'])
        self.assertEqual(full, [0])
