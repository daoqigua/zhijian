import copy
import importlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import fitz

ROOT = Path(__file__).resolve().parents[1]


def iou(a, b):
    a, b = fitz.Rect(a), fitz.Rect(b)
    intersection = (a & b).get_area()
    return intersection / (a.get_area() + b.get_area() - intersection)


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('semantic.provenance'), 'source-text inline localization is required')
        self.refine = importlib.import_module('semantic.provenance').refine_inline_regions
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'source.pdf'

    def make_pdf(self, lines):
        with fitz.open() as pdf:
            page = pdf.new_page(width=600, height=400)
            for y, text in lines:
                page.insert_text((50, y), text, fontsize=12)
            pdf.save(self.path)
        with fitz.open(self.path) as pdf:
            rects = [fitz.Rect(b[:4]) for b in pdf[0].get_text('blocks')]
        parent = rects[0]
        for rect in rects[1:]:
            parent |= rect
        return list(parent)

    def document(self, parent, runs, formulas=None):
        if formulas is None:
            formulas = [{'id': r['formula_id'], 'latex': 'x', 'inline': True, 'page': 0,
                         'bbox': list(parent), 'crop_scope': 'parent_block', 'status': 'review',
                         'checks': {'accuracy_proven': False}} for r in runs if r['type'] == 'math']
        return {'schema_version': 1, 'blocks': [{'id': 'parent', 'type': 'paragraph', 'page': 0,
                                               'bbox': list(parent), 'runs': runs}],
                'formulas': formulas, 'quality': {'warnings': []}}

    def test_source_benchmark_first_five_match_true_tex_formula_regions(self):
        source = ROOT / 'benchmark' / 'generated' / 'smoke.pdf'
        gold_path = ROOT / 'benchmark' / 'generated' / 'ground_truth.json'
        raw_path = ROOT / 'artifacts' / 'paddle_smoke.assets' / 'paddle-page-0.json'
        if not all(path.exists() for path in (source, gold_path, raw_path)):
            self.skipTest('Generated TeX benchmark and Paddle source fixture are unavailable')
        gold = json.loads(gold_path.read_text(encoding='utf-8'))['formulas'][:5]
        raw = json.loads(raw_path.read_text(encoding='utf-8'))
        with fitz.open(source) as pdf:
            page_rect = pdf[0].rect
        document = {'blocks': [], 'formulas': [], 'quality': {'warnings': []}}
        originals = {}
        for formula in gold:
            fid = formula['formula_id']
            block = next(b for b in raw['parsing_res_list'] if b.get('block_content', '').startswith(fid))
            x0, y0, x1, y1 = block['block_bbox']
            parent = [x0 * page_rect.width / raw['width'], y0 * page_rect.height / raw['height'],
                      x1 * page_rect.width / raw['width'], y1 * page_rect.height / raw['height']]
            originals[fid] = parent
            document['formulas'].append({'id': fid, 'latex': formula['latex'], 'inline': True,
                                         'page': 0, 'bbox': parent[:], 'crop_scope': 'parent_block'})
            document['blocks'].append({'id': 'p-' + fid, 'type': 'paragraph', 'page': 0, 'bbox': parent[:],
                'runs': [{'type': 'text', 'text': fid + '：在正文中计算 '},
                         {'type': 'math', 'formula_id': fid},
                         {'type': 'text', 'text': '，保持前后文字的正确顺序。'}]})
        result = self.refine(document, source)
        for formula, truth in zip(result['formulas'], gold):
            with self.subTest(formula=formula['id']):
                self.assertEqual(formula['crop_scope'], 'formula')
                self.assertTrue(formula['checks']['source_region_localized'])
                self.assertGreater(iou(formula['bbox'], truth['bbox']), .70)
                self.assertGreater(iou(formula['bbox'], truth['bbox']), iou(originals[formula['id']], truth['bbox']))
                self.assertAlmostEqual(formula['bbox'][1], originals[formula['id']][1], places=4)
                self.assertAlmostEqual(formula['bbox'][3], originals[formula['id']][3], places=4)
                self.assertEqual(formula['latex'], truth['latex'])
                self.assertNotEqual(formula.get('status'), 'accepted')

    def test_multiple_math_runs_use_nearest_anchors_in_order(self):
        parent = self.make_pdf([(100, 'alpha x+1 between y-2 omega')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' between '}, {'type': 'math', 'formula_id': 'b'},
                {'type': 'text', 'text': ' omega'}]
        result = self.refine(self.document(parent, runs), self.path)
        first, second = result['formulas']
        self.assertLess(first['bbox'][2], second['bbox'][0])
        with fitz.open(self.path) as pdf:
            self.assertTrue(fitz.Rect(first['bbox']).contains(pdf[0].search_for('x+1')[0]))
            self.assertTrue(fitz.Rect(second['bbox']).contains(pdf[0].search_for('y-2')[0]))
        self.assertEqual([f['crop_scope'] for f in result['formulas']], ['formula', 'formula'])
        self.assertEqual([f['status'] for f in result['formulas']], ['review', 'review'])
        self.assertEqual(result['blocks'][0]['runs'], runs)

    def test_multiline_parent_uses_anchor_line_for_inline_crop(self):
        parent = self.make_pdf([(100, 'alpha x+1 omega'), (140, 'unrelated second line')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' omega'}]
        result = self.refine(self.document(parent, runs), self.path)
        formula = result['formulas'][0]
        self.assertEqual(formula['crop_scope'], 'formula')
        self.assertLess(formula['bbox'][3], parent[3])
        with fitz.open(self.path) as pdf:
            self.assertTrue(fitz.Rect(formula['bbox']).contains(pdf[0].search_for('x+1')[0]))

    def test_repeated_anchor_matches_can_be_resolved_only_by_unique_run_order(self):
        parent = self.make_pdf([(100, 'alpha x omega alpha y omega')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' omega alpha '}, {'type': 'math', 'formula_id': 'b'},
                {'type': 'text', 'text': ' omega'}]
        result = self.refine(self.document(parent, runs), self.path)
        self.assertTrue(all(f['checks']['source_region_localized'] for f in result['formulas']))
        self.assertLess(result['formulas'][0]['bbox'][2], result['formulas'][1]['bbox'][0])

    def test_reversed_unique_matches_do_not_override_source_order(self):
        parent = self.make_pdf([(100, 'gamma y-2 delta     alpha x+1 beta')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' beta'}, {'type': 'text', 'text': 'gamma '},
                {'type': 'math', 'formula_id': 'b'}, {'type': 'text', 'text': ' delta'}]
        document = self.document(parent, runs)
        for formula, latex in zip(document['formulas'], ('x+1', 'y-2')):
            formula['latex'] = latex
        result = self.refine(document, self.path)
        for formula in result['formulas']:
            self.assertEqual(formula['crop_scope'], 'parent_block')
            self.assertEqual(formula['bbox'], parent)
            self.assertFalse(formula['checks']['source_region_localized'])
            self.assertIn('order', formula['checks']['source_region_warning'])
            self.assertEqual(formula['status'], 'review')
        self.assertEqual(len(result['quality']['warnings']), 2)
        snapshot = copy.deepcopy(result)
        self.assertEqual(self.refine(result, self.path), snapshot)

    def test_ordered_matches_on_next_line_can_restart_at_left_margin(self):
        parent = self.make_pdf([(100, 'long introductory text alpha x+1 beta'),
                                (140, 'gamma y-2 delta')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' beta'}, {'type': 'text', 'text': 'gamma '},
                {'type': 'math', 'formula_id': 'b'}, {'type': 'text', 'text': ' delta'}]
        first, second = self.refine(self.document(parent, runs), self.path)['formulas']
        self.assertEqual([first['crop_scope'], second['crop_scope']], ['formula', 'formula'])
        self.assertGreater(first['bbox'][0], second['bbox'][0])
        self.assertLess(first['bbox'][3], second['bbox'][1])

    def test_missing_or_different_line_anchors_keep_parent_and_explicit_warning(self):
        parent = self.make_pdf([(100, 'alpha x+1'), (140, 'omega')])
        for before, after in [('alpha ', ' omega'), ('missing literal ', ' omega')]:
            with self.subTest(before=before):
                document = self.document(parent, [{'type': 'text', 'text': before},
                    {'type': 'math', 'formula_id': 'a'}, {'type': 'text', 'text': after}])
                result = self.refine(document, self.path)
                formula = result['formulas'][0]
                self.assertEqual(formula['bbox'], parent)
                self.assertEqual(formula['crop_scope'], 'parent_block')
                self.assertFalse(formula['checks']['source_region_localized'])
                self.assertIn('parent', formula['checks']['source_region_warning'])
                self.assertTrue(result['quality']['warnings'])

    def test_ambiguous_single_formula_does_not_choose_arbitrary_repeated_text(self):
        parent = self.make_pdf([(100, 'alpha x omega alpha y omega')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' omega'}]
        result = self.refine(self.document(parent, runs), self.path)
        self.assertEqual(result['formulas'][0]['bbox'], parent)
        self.assertFalse(result['formulas'][0]['checks']['source_region_localized'])

    def test_consecutive_math_without_separating_text_keeps_shared_parent(self):
        parent = self.make_pdf([(100, 'alpha x+y omega')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': '   '}, {'type': 'math', 'formula_id': 'b'},
                {'type': 'text', 'text': ' omega'}]
        result = self.refine(self.document(parent, runs), self.path)
        self.assertTrue(all(f['bbox'] == parent for f in result['formulas']))
        self.assertTrue(all(not f['checks']['source_region_localized'] for f in result['formulas']))

    def test_table_cell_runs_localize_without_changing_other_cells(self):
        parent = self.make_pdf([(100, 'alpha x+1 omega')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' omega'}]
        document = self.document(parent, runs)
        document['blocks'] = [{'id': 'table', 'type': 'table', 'page': 0, 'bbox': parent,
                               'rows': [[{'runs': runs}, {'text': 'unchanged'}]]}]
        original_table = copy.deepcopy(document['blocks'])
        result = self.refine(document, self.path)
        self.assertTrue(result['formulas'][0]['checks']['source_region_localized'])
        self.assertEqual(result['blocks'], original_table)

    def test_isolated_inline_formula_localizes_from_unique_text_sequence(self):
        parent = self.make_pdf([(100, 'Here N = 6 and the text continues.')])
        document = {
            'formulas': [{
                'id': 'isolated', 'page': 0, 'bbox': parent[:],
                'inline': True, 'latex': 'N = 6', 'crop_scope': 'formula',
                'status': 'review', 'checks': {},
            }],
            'blocks': [],
            'quality': {'warnings': []},
        }

        result = self.refine(document, self.path)
        formula = result['formulas'][0]

        self.assertEqual(formula['source_region']['method'],
                         'pdf_exact_formula_text')
        self.assertTrue(formula['checks']['source_region_localized'])
        self.assertGreaterEqual(formula['bbox'][0], 45)
        self.assertLess(formula['bbox'][2], 110)
        self.assertLess(fitz.Rect(formula['bbox']).get_area(),
                        fitz.Rect(parent).get_area() * .5)

    def test_isolated_inline_formula_localizes_across_latex_ellipsis(self):
        parent = self.make_pdf(
            [(100, 'Long surrounding prose before the formula '
                   'p(z1)...p(zk) and long surrounding prose after it.')]
        )
        document = {
            'formulas': [{
                'id': 'ellipsis', 'page': 0, 'bbox': parent[:],
                'inline': True, 'latex': r'p(z_{1})\ldots p(z_{k})',
                'crop_scope': 'formula', 'status': 'review', 'checks': {},
            }],
            'blocks': [],
            'quality': {'warnings': []},
        }

        result = self.refine(document, self.path)
        formula = result['formulas'][0]

        self.assertEqual(formula['source_region']['method'],
                         'pdf_exact_formula_text')
        self.assertTrue(formula['checks']['source_region_localized'])
        self.assertLess(fitz.Rect(formula['bbox']).get_area(),
                        fitz.Rect(parent).get_area() * .5)

    def test_isolated_inline_formula_localizes_across_line_and_subscript_ambiguity(self):
        # Real VAE holdout failure: the formula crosses a PDF line break and
        # the text layer exposes a subscript L as "1". The formula still has
        # one unambiguous long source match, so retaining the whole paragraph
        # is unnecessary.
        parent = self.make_pdf([
            (70, 'This long surrounding prose line belongs to the same paragraph '
                 'and must not become part of the formula crop.'),
            (100, 'Before p(x|zL)p(zL|zL-1)'),
            (130, '...p(z1|z0) after'),
            (160, 'Another long surrounding prose line remains outside the '
                  'localized formula region.'),
        ])
        document = {
            'formulas': [{
                'id': 'cross-line',
                'page': 0,
                'bbox': parent[:],
                'inline': True,
                'latex': (
                    r'p(\mathbf{x}|\mathbf{z}_{L})'
                    r'p(\mathbf{z}_{L}|\mathbf{z}_{L-1})'
                    r'\ldots p(\mathbf{z}_{L}|\mathbf{z}_{0})'
                ),
                'crop_scope': 'parent_block',
                'status': 'review',
                'checks': {},
            }],
            'blocks': [],
            'quality': {'warnings': []},
        }

        result = self.refine(document, self.path)
        formula = result['formulas'][0]

        self.assertEqual(formula['crop_scope'], 'formula')
        self.assertEqual(formula['source_region']['method'],
                         'pdf_approximate_formula_text')
        self.assertTrue(formula['checks']['source_region_localized'])
        with fitz.open(self.path) as pdf:
            first = pdf[0].search_for('p(x|zL)p(zL|zL-1)')[0]
            second = pdf[0].search_for('...p(z1|z0)')[0]
            found = fitz.Rect(formula['bbox'])
            self.assertTrue(found.contains(first))
            self.assertTrue(found.contains(second))

    def test_ambiguous_isolated_inline_formula_keeps_parent_region(self):
        parent = self.make_pdf([(100, 'Use i here and i again.')])
        document = {
            'formulas': [{
                'id': 'ambiguous', 'page': 0, 'bbox': parent[:],
                'inline': True, 'latex': 'i', 'crop_scope': 'formula',
                'status': 'review', 'checks': {},
            }],
            'blocks': [],
            'quality': {'warnings': []},
        }

        result = self.refine(document, self.path)
        formula = result['formulas'][0]

        self.assertEqual(formula['bbox'], parent)
        self.assertFalse(formula['checks'].get('source_region_localized'))

    def test_formula_substring_inside_prose_word_does_not_localize(self):
        parent = self.make_pdf([(100, 'Long surrounding prose contains alphabet and more words.')])
        document = self.document(parent, [], formulas=[{
            'id': 'substring', 'page': 0, 'bbox': parent[:], 'inline': True,
            'latex': 'alpha', 'crop_scope': 'parent_block', 'checks': {},
        }])
        formula = self.refine(document, self.path)['formulas'][0]
        self.assertEqual(formula['crop_scope'], 'parent_block')

    def test_exact_formula_fallback_clears_stale_localization_warning(self):
        parent = self.make_pdf([(100, 'Here N = 6 and the text continues.')])
        runs = [
            {'type': 'text', 'text': 'missing left anchor'},
            {'type': 'math', 'formula_id': 'isolated'},
            {'type': 'text', 'text': 'missing right anchor'},
        ]
        document = self.document(
            parent,
            runs,
            formulas=[{
                'id': 'isolated', 'page': 0, 'bbox': parent[:],
                'inline': True, 'latex': 'N = 6',
                'crop_scope': 'parent_block', 'status': 'review',
                'checks': {},
            }],
        )

        result = self.refine(document, self.path)
        formula = result['formulas'][0]

        self.assertTrue(formula['checks']['source_region_localized'])
        self.assertNotIn('source_region_warning', formula['checks'])
        self.assertFalse(any(
            'source localization uncertain' in warning
            for warning in result['quality']['warnings']
        ))

    def test_existing_precise_boxes_are_untouched_and_refinement_is_idempotent(self):
        parent = self.make_pdf([(100, 'alpha x+1 omega')])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': ' omega'}]
        result = self.refine(self.document(parent, runs), self.path)
        snapshot = copy.deepcopy(result)
        self.assertEqual(self.refine(result, self.path), snapshot)
        exact = self.document(parent, runs)
        exact['formulas'][0]['crop_scope'] = 'formula'
        snapshot = copy.deepcopy(exact)
        self.assertEqual(self.refine(exact, self.path), snapshot)

    def test_missing_surrounding_anchor_leaves_parent(self):
        parent = self.make_pdf([(100, 'x+1 omega')])
        result = self.refine(self.document(parent, [{'type': 'math', 'formula_id': 'a'},
                            {'type': 'text', 'text': ' omega'}]), self.path)
        self.assertEqual(result['formulas'][0]['bbox'], parent)
        self.assertFalse(result['formulas'][0]['checks']['source_region_localized'])

    def test_literal_anchors_enclosing_only_whitespace_do_not_invent_a_formula(self):
        parent = self.make_pdf([(100, 'alpha     omega')])
        result = self.refine(self.document(parent, [{'type': 'text', 'text': 'alpha '},
                            {'type': 'math', 'formula_id': 'a'},
                            {'type': 'text', 'text': ' omega'}]), self.path)
        self.assertEqual(result['formulas'][0]['bbox'], parent)
        self.assertFalse(result['formulas'][0]['checks']['source_region_localized'])

    def test_scanned_page_with_no_searchable_text_retains_parent(self):
        parent = [30, 60, 400, 130]
        with fitz.open() as pdf:
            page = pdf.new_page(width=600, height=400)
            page.draw_rect(fitz.Rect(100, 90, 160, 110), color=(0, 0, 0))
            pdf.save(self.path)
        document = self.document(parent, [{'type': 'text', 'text': 'alpha '},
                       {'type': 'math', 'formula_id': 'a'}, {'type': 'text', 'text': ' omega'}])
        result = self.refine(document, self.path)
        self.assertEqual(result['formulas'][0]['bbox'], parent)
        self.assertFalse(result['formulas'][0]['checks']['source_region_localized'])
        snapshot = copy.deepcopy(result)
        self.assertEqual(self.refine(result, self.path), snapshot, 'uncertain warnings must not accumulate')

    def test_kerned_cjk_latin_anchor_match_is_merged(self):
        # Real KYFORM1 failure: insert_text emits 当 and x with kerned word boxes,
        # so search_for('当x') returns two rects and the compact-equality guard
        # rejected a legitimate anchor. Adjacent same-line fragments must merge.
        with fitz.open() as pdf:
            page = pdf.new_page(width=600, height=400)
            page.insert_text((50, 100), '当x→0时，有', fontsize=12, fontname='china-s')
            pdf.save(self.path)
        with fitz.open(self.path) as pdf:
            rects = [fitz.Rect(b[:4]) for b in pdf[0].get_text('blocks')]
        parent = list(rects[0])
        runs = [{'type': 'text', 'text': '当'}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': '时，有'}]
        result = self.refine(self.document(parent, runs), self.path)
        formula = result['formulas'][0]
        self.assertTrue(formula['checks']['source_region_localized'], formula['checks'])
        with fitz.open(self.path) as pdf:
            self.assertTrue(fitz.Rect(formula['bbox']).contains(pdf[0].search_for('→0')[0]))

    def test_fullwidth_punctuation_variant_still_finds_anchor(self):
        # Model text says '时，有' while the PDF contains halfwidth '时,'; anchor
        # search must try punctuation-width variants before giving up.
        with fitz.open() as pdf:
            page = pdf.new_page(width=600, height=400)
            page.insert_text((50, 100), 'alpha x+1 时,有 omega', fontsize=12, fontname='china-s')
            pdf.save(self.path)
        with fitz.open(self.path) as pdf:
            rects = [fitz.Rect(b[:4]) for b in pdf[0].get_text('blocks')]
        parent = list(rects[0])
        runs = [{'type': 'text', 'text': 'alpha '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': '时，有'}]
        result = self.refine(self.document(parent, runs), self.path)
        formula = result['formulas'][0]
        self.assertTrue(formula['checks']['source_region_localized'], formula['checks'])
        with fitz.open(self.path) as pdf:
            self.assertTrue(fitz.Rect(formula['bbox']).contains(pdf[0].search_for('x+1')[0]))

    def test_single_cjk_char_anchor_with_unique_match_localizes(self):
        # A single CJK character is information-dense; when it occurs exactly
        # once inside the parent it is a trustworthy anchor (KYFORM1 '当').
        with fitz.open() as pdf:
            page = pdf.new_page(width=600, height=400)
            page.insert_text((50, 100), '当x→0时，有', fontsize=12, fontname='china-s')
            pdf.save(self.path)
        with fitz.open(self.path) as pdf:
            rects = [fitz.Rect(b[:4]) for b in pdf[0].get_text('blocks')]
        parent = list(rects[0])
        runs = [{'type': 'text', 'text': '当 '}, {'type': 'math', 'formula_id': 'a'},
                {'type': 'text', 'text': '时，有'}]
        result = self.refine(self.document(parent, runs), self.path)
        formula = result['formulas'][0]
        self.assertTrue(formula['checks']['source_region_localized'], formula['checks'])


if __name__ == '__main__':
    unittest.main()
