import importlib.util
import json
import unittest.mock
import tempfile
import unittest
from pathlib import Path

import fitz


class PipelineContractTests(unittest.TestCase):
    def test_output_cannot_replace_source_or_ir(self):
        from semantic.pipeline import validate_output_path
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);src=root/'source.pdf';src.write_bytes(b'%PDF-test')
            with self.assertRaises(ValueError):validate_output_path(src,[src])
            ir=root/'source.semantic.json';ir.write_text('{}')
            with self.assertRaises(ValueError):validate_output_path(ir,[ir])
            validate_output_path(root/'out.docx',[src,ir])
    def test_pipeline_module_exists(self):
        self.assertIsNotNone(importlib.util.find_spec('semantic.pipeline'))

    def test_formula_ids_are_stable_and_inline_links_preserved(self):
        from semantic.pipeline import prepare_document
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / 'source.pdf'
            p = fitz.open()
            p.new_page().insert_text((60, 60), 'Equation x = 1')
            p.save(pdf)
            p.close()
            source = {'blocks': [{'id': 'p0', 'type': 'paragraph', 'page': 0,
                       'bbox': [50, 40, 300, 80], 'runs': [
                           {'type': 'text', 'text': 'Equation '},
                           {'type': 'math', 'formula_id': 'old'}]}],
                      'formulas': [{'id': 'old', 'page': 0, 'inline': True,
                                    'bbox': [100, 45, 160, 65], 'latex': 'x=1'}]}
            a = prepare_document(json.loads(json.dumps(source)), pdf, root/'a')
            b = prepare_document(json.loads(json.dumps(source)), pdf, root/'b')
            self.assertEqual(a['formulas'][0]['id'], b['formulas'][0]['id'])
            self.assertEqual(a['blocks'][0]['runs'][1]['formula_id'], a['formulas'][0]['id'])
            self.assertTrue(Path(a['formulas'][0]['crop']).is_file())
            from PIL import Image
            with Image.open(a['formulas'][0]['crop']) as crop:
                crop_width = crop.width
            self.assertGreater(crop_width, (160 - 100) * 3, 'formula crops need context margin')
            self.assertEqual(a['source']['pages'], 1)
            self.assertTrue(Path(a['source']['path']).is_relative_to(root/'a'))
            self.assertTrue(Path(a['source']['path']).is_file())
            self.assertFalse(a['formulas'][0].get('reviewed', False))

    def test_display_formula_crop_keeps_vertical_glyph_context(self):
        from semantic.pipeline import prepare_document
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); pdf = root / 'source.pdf'
            p = fitz.open(); page = p.new_page(width=300, height=200)
            page.insert_text((60, 70), 'integral x dx = y')
            p.save(pdf); p.close()
            d = prepare_document({'blocks': [{'type': 'formula', 'page': 0,
                                               'bbox': [50, 45, 180, 80]}],
                                  'formulas': [{'id': 'old', 'page': 0, 'inline': False,
                                                'bbox': [60, 50, 170, 75], 'latex': r'\\int x\\,dx=y'}]},
                                 pdf, root / 'assets')
            with Image.open(d['formulas'][0]['crop']) as crop:
                height = crop.height
            self.assertGreaterEqual(height, (25 + 2) * 3)

    def test_display_formula_crop_excludes_previous_text_line(self):
        from semantic.pipeline import prepare_document
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); pdf = root / 'source.pdf'
            p = fitz.open(); page = p.new_page(width=300, height=200)
            page.insert_text((60, 92), 'X X X')
            page.insert_text((60, 105), 'y = x')
            p.save(pdf); p.close()
            d = prepare_document({'blocks': [{'type': 'formula', 'page': 0,
                                              'bbox': [60, 95, 180, 107]}],
                                  'formulas': [{'id': 'f', 'page': 0, 'inline': False,
                                                'bbox': [60, 95, 180, 107], 'latex': 'y=x'}]},
                                 pdf, root / 'assets')
            img = Image.open(d['formulas'][0]['crop']).convert('L')
            pixels = img.load()
            top_dark = sum(1 for y in range(3) for x in range(img.width)
                           if pixels[x, y] < 200)
            self.assertEqual(top_dark, 0,
                             'crop top rows must not contain the previous text line')

    def test_display_formula_crop_keeps_ink_rising_above_bbox(self):
        from semantic.pipeline import prepare_document
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); pdf = root / 'source.pdf'
            p = fitz.open(); page = p.new_page(width=300, height=200)
            page.insert_text((60, 70), '(', fontsize=24)
            p.save(pdf); p.close()
            d = prepare_document({'blocks': [{'type': 'formula', 'page': 0,
                                              'bbox': [60, 60, 80, 75]}],
                                  'formulas': [{'id': 'f', 'page': 0, 'inline': False,
                                                'bbox': [60, 60, 80, 75], 'latex': '('*1}]},
                                 pdf, root / 'assets')
            with Image.open(d['formulas'][0]['crop']) as crop:
                height = crop.height
            self.assertGreaterEqual(height, (15 + 2 + 6) * 3,
                                    'glyphs rising above the bbox must stay inside the crop')

    def test_narrow_inline_formula_is_marked_for_source_review(self):
        from semantic.pipeline import prepare_document
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); pdf=root/'source.pdf'; p=fitz.open(); p.new_page().insert_text((60,60),'x_0'); p.save(pdf); p.close()
            d=prepare_document({'blocks':[{'type':'paragraph','page':0,'runs':[{'type':'math','formula_id':'old'}]}],
                'formulas':[{'id':'old','page':0,'inline':True,'bbox':[100,45,110,65],'latex':'x_0'}]},pdf,root/'a')
            self.assertTrue(d['formulas'][0]['checks']['source_region_uncertain'])

    def test_unknown_page_and_empty_parser_output_do_not_succeed(self):
        from semantic.pipeline import prepare_document
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root/'source.pdf'
            p = fitz.open(); p.new_page(); p.save(pdf); p.close()
            with self.assertRaises(ValueError):
                prepare_document({'blocks': [], 'formulas': []}, pdf, root/'assets')
            with self.assertRaises(ValueError):
                prepare_document({'blocks': [{'type': 'paragraph','text': 'a','page': 8}],
                                  'formulas': []}, pdf, root/'assets')

    def test_qualification_is_never_implied_by_model_output(self):
        from semantic.pipeline import prepare_document
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); pdf = root/'source.pdf'
            p = fitz.open(); p.new_page(); p.save(pdf); p.close()
            d = prepare_document({'blocks': [{'type':'formula','page':0,'formula_id':'a'}],
                 'formulas':[{'id':'a','page':0,'bbox':[20,20,100,50],
                 'latex':'x=1','status':'accepted','reviewed':True,
                 'checks':{'independently_validated':True,'validation_source':'model'}}],
                 'quality':{'grade':'passed','qualified':True,'warnings':['Uncertain inline crop']}},pdf,root/'assets')
            self.assertFalse(d['formulas'][0]['reviewed'])
            self.assertEqual(d['formulas'][0]['status'], 'review')
            self.assertFalse(d['quality'].get('qualified',False))
            self.assertFalse(d['formulas'][0]['checks'].get('independently_validated',False))
            self.assertIn('Uncertain inline crop',d['quality']['warnings'])

    def test_inline_formulas_can_share_a_parent_crop_without_duplicate_ids(self):
        from semantic.pipeline import prepare_document
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);pdf=root/'source.pdf'
            p=fitz.open();p.new_page();p.save(pdf);p.close()
            d=prepare_document({'blocks':[{'type':'paragraph','page':0,'runs':[
                {'type':'math','formula_id':'a'},{'type':'math','formula_id':'b'}]}],
                'formulas':[{'id':v,'page':0,'bbox':[20,20,200,50],
                             'inline':True,'latex':'x='+str(i),'crop_scope':'parent_block'}
                            for i,v in enumerate(['a','b'])]},pdf,root/'assets')
            ids=[f['id'] for f in d['formulas']]
            self.assertEqual(len(set(ids)),2)
            self.assertEqual([r['formula_id'] for r in d['blocks'][0]['runs']],ids)

    def test_source_equation_number_is_attached_without_leaving_a_separate_paragraph(self):
        from semantic.pipeline import associate_source_equation_numbers
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); pdf=root/'source.pdf'
            p=fitz.open(); page=p.new_page(); page.insert_text((50, 60), '(8).'); p.save(pdf); p.close()
            document={'blocks':[
                {'id':'number','type':'paragraph','page':0,'text':'(8).','bbox':[45,45,80,70]},
                {'id':'formula','type':'formula','page':0,'formula_id':'f-8','bbox':[85,45,220,75]}],
                'formulas':[{'id':'f-8','page':0,'inline':False,'bbox':[85,45,220,75],
                             'latex':r'\sqrt{x}','status':'review'}]}
            associate_source_equation_numbers(document,pdf)
            self.assertEqual(document['formulas'][0]['equation_number'],'(8).')
            self.assertEqual(document['blocks'][0]['equation_number'],'(8).')
            self.assertEqual([b['type'] for b in document['blocks']],['formula'])

    def test_source_left_list_numbers_override_missing_or_wrong_formula_prefixes(self):
        from semantic.pipeline import reconcile_source_list_numbers
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); pdf=root/'source.pdf'
            p=fitz.open(); page=p.new_page()
            page.insert_text((66, 60), '4.')
            page.insert_text((66, 90), '2.')
            p.save(pdf); p.close()
            document={'blocks':[
                {'id':'display','type':'formula','page':0,'formula_id':'f-4','bbox':[66,48,220,65]},
                {'id':'inline','type':'paragraph','page':0,'bbox':[66,78,220,95],
                 'runs':[{'type':'math','formula_id':'f-2'}]}],
                'formulas':[
                    {'id':'f-4','page':0,'inline':False,'bbox':[66,48,220,65],
                     'latex':r'1.\frac{1}{x}'},
                    {'id':'f-2','page':0,'inline':True,'bbox':[66,78,220,95],
                     'latex':r'x^{2}'}]}
            reconcile_source_list_numbers(document,pdf)
            self.assertEqual(document['formulas'][0]['list_number'],'4.')
            self.assertEqual(document['formulas'][0]['latex'],r'\frac{1}{x}')
            self.assertEqual(document['blocks'][0]['list_number'],'4.')
            self.assertEqual(document['formulas'][1]['list_number'],'2.')
            self.assertEqual(document['blocks'][1]['runs'][0],
                             {'type':'text','text':'2. '})
            self.assertEqual(document['blocks'][1]['runs'][1]['formula_id'],'f-2')

    def test_prepare_document_applies_source_list_number_reconciliation(self):
        from semantic.pipeline import prepare_document
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); pdf=root/'source.pdf'
            p=fitz.open(); page=p.new_page()
            page.insert_text((66, 60), '2.')
            page.insert_text((90, 60), 'x^2')
            p.save(pdf); p.close()
            document={'blocks':[
                {'id':'line','type':'paragraph','page':0,'bbox':[66,48,220,65],
                 'runs':[{'type':'math','formula_id':'old'}]}],
                'formulas':[{'id':'old','page':0,'inline':True,'bbox':[66,48,220,65],
                             'latex':r'x^{2}'}]}
            prepared=prepare_document(document,pdf,root/'assets')
            formula=prepared['formulas'][0]
            self.assertEqual(formula['list_number'],'2.')
            self.assertEqual(prepared['blocks'][0]['runs'][0],
                             {'type':'text','text':'2. '})
            self.assertEqual(prepared['blocks'][0]['runs'][1]['formula_id'],formula['id'])

    def test_standalone_table_operator_is_demoted_to_text(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'table',
                'rows': [[{
                    'text': r'112 $ \times $ 112',
                    'runs': [
                        {'type': 'text', 'text': '112 '},
                        {'type': 'math', 'formula_id': 'operator'},
                        {'type': 'text', 'text': ' 112'},
                    ],
                }]],
            }],
            'formulas': [{
                'id': 'operator', 'latex': r'\times', 'inline': True,
            }],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'], [])
        runs = result['blocks'][0]['rows'][0][0]['runs']
        self.assertTrue(all(run['type'] == 'text' for run in runs))
        self.assertEqual(''.join(run['text'] for run in runs), '112 × 112')
        self.assertIn('table', result['quality']['warnings'][0])

    def test_standalone_footnote_marker_is_demoted_to_text(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'paragraph',
                'text': 'Diederik P. Kingma $ ^{*} $\nUniversity of Amsterdam',
                'runs': [
                    {'type': 'text', 'text': 'Diederik P. Kingma '},
                    {'type': 'math', 'formula_id': 'footnote'},
                ],
            }],
            'formulas': [{
                'id': 'footnote', 'latex': '^{*}', 'inline': True,
            }],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'], [])
        runs = result['blocks'][0]['runs']
        self.assertTrue(all(run['type'] == 'text' for run in runs))
        self.assertEqual(''.join(run['text'] for run in runs),
                         'Diederik P. Kingma *')
        self.assertIn('footnote', result['quality']['warnings'][0])

    def test_numeric_and_dagger_affiliation_markers_are_demoted(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'paragraph',
                'runs': [
                    {'type': 'text', 'text': 'Alice '},
                    {'type': 'math', 'formula_id': 'number-marker'},
                    {'type': 'text', 'text': ', Bob '},
                    {'type': 'math', 'formula_id': 'dagger-marker'},
                ],
            }],
            'formulas': [
                {'id': 'number-marker', 'latex': '^{1,3}', 'inline': True},
                {'id': 'dagger-marker', 'latex': r'^{\dagger}', 'inline': True},
            ],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'], [])
        self.assertEqual(result['blocks'][0]['runs'],
                         [{'type': 'text', 'text': 'Alice 1,3, Bob †'}])
        self.assertIn('footnote', result['quality']['warnings'][0])

    def test_symbol_inside_word_is_demoted_without_splitting_text(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'paragraph',
                'runs': [
                    {'type': 'text', 'text': 'propa'},
                    {'type': 'math', 'formula_id': 'hyphen'},
                    {'type': 'text', 'text': 'gation'},
                ],
            }],
            'formulas': [{
                'id': 'hyphen', 'latex': r'\neg', 'inline': True,
            }],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'], [])
        self.assertEqual(result['blocks'][0]['runs'],
                         [{'type': 'text', 'text': 'propagation'}])

    def test_neg_followed_by_unspaced_lowercase_suffix_is_demoted(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'paragraph',
                'runs': [
                    {'type': 'text', 'text': 'deps on  '},
                    {'type': 'math', 'formula_id': 'misordered-neg'},
                    {'type': 'text', 'text': 'agation, we'},
                ],
            }],
            'formulas': [{
                'id': 'misordered-neg', 'latex': r'\neg', 'inline': True,
            }],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'], [])
        self.assertEqual(
            ''.join(run.get('text', '') for run in result['blocks'][0]['runs']),
            'deps on  agation, we')

    def test_spaced_negation_expression_is_not_demoted(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'paragraph',
                'runs': [
                    {'type': 'text', 'text': 'logical '},
                    {'type': 'math', 'formula_id': 'real-neg'},
                    {'type': 'text', 'text': ' y'},
                ],
            }],
            'formulas': [{
                'id': 'real-neg', 'latex': r'\neg', 'inline': True,
            }],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'][0]['id'], 'real-neg')
        self.assertEqual(result['blocks'][0]['runs'][1],
                         {'type': 'math', 'formula_id': 'real-neg'})

    def test_simple_symbol_without_source_character_is_demoted(self):
        from semantic.pipeline import demote_misaligned_source_symbols
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / 'source.pdf'
            p = fitz.open()
            page = p.new_page(width=300, height=200)
            page.insert_text((60, 60), 'requiring lower')
            p.save(pdf)
            p.close()
            with fitz.open(pdf) as source:
                word = fitz.Rect(source[0].search_for('requiring')[0])
            document = {
                'blocks': [{
                    'type': 'paragraph',
                    'page': 0,
                    'runs': [{'type': 'math', 'formula_id': 'fragment'}],
                }],
                'formulas': [{
                    'id': 'fragment',
                    'page': 0,
                    'inline': True,
                    'bbox': [word.x0 + 5, word.y0 + 1, word.x0 + 27, word.y1 - 1],
                    'latex': 'x',
                }],
            }

            result = demote_misaligned_source_symbols(document, pdf)

            self.assertEqual(result['formulas'], [])
            self.assertEqual(result['blocks'][0]['runs'],
                             [{'type': 'text', 'text': ''}])

    def test_simple_symbol_with_matching_source_character_is_preserved(self):
        from semantic.pipeline import demote_misaligned_source_symbols
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / 'source.pdf'
            p = fitz.open()
            page = p.new_page(width=300, height=200)
            page.insert_text((60, 60), 'x is the input')
            p.save(pdf)
            p.close()
            with fitz.open(pdf) as source:
                word = fitz.Rect(source[0].search_for('x')[0])
            document = {
                'blocks': [{
                    'type': 'paragraph',
                    'page': 0,
                    'runs': [{'type': 'math', 'formula_id': 'real-x'}],
                }],
                'formulas': [{
                    'id': 'real-x',
                    'page': 0,
                    'inline': True,
                    'bbox': list(word),
                    'latex': 'x',
                }],
            }

            result = demote_misaligned_source_symbols(document, pdf)

            self.assertEqual(result['formulas'][0]['id'], 'real-x')
            self.assertEqual(result['blocks'][0]['runs'][0],
                             {'type': 'math', 'formula_id': 'real-x'})

    def test_real_math_inside_table_is_not_demoted(self):
        from semantic.pipeline import demote_nonformula_fragments
        document = {
            'blocks': [{
                'type': 'table',
                'rows': [[{
                    'text': '$ x_i + 1 $',
                    'runs': [{'type': 'math', 'formula_id': 'real-math'}],
                }]],
            }],
            'formulas': [{
                'id': 'real-math', 'latex': r'x_i + 1', 'inline': True,
            }],
        }

        result = demote_nonformula_fragments(document)

        self.assertEqual(result['formulas'][0]['id'], 'real-math')
        self.assertEqual(result['blocks'][0]['rows'][0][0]['runs'],
                         [{'type': 'math', 'formula_id': 'real-math'}])

    def test_source_code_lines_are_rebuilt_into_one_block_without_math(self):
        from semantic.pipeline import reconstruct_source_code_blocks
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / 'source.pdf'
            code_font = Path(r'C:\Windows\Fonts\consola.ttf')
            p = fitz.open()
            page = p.new_page(width=300, height=150)
            page.insert_text((35, 60), '3', fontname='tiro', fontsize=10)
            page.insert_text(
                (70, 60), '# comment', fontname='Code', fontfile=str(code_font), fontsize=10)
            page.insert_text((35, 85), '10', fontname='tiro', fontsize=10)
            page.insert_text(
                (70, 85), 'L, HALF = 10000.0  # x=±HALF',
                fontname='Code', fontfile=str(code_font), fontsize=10)
            p.save(pdf)
            p.close()
            source = fitz.open(pdf)
            math_bbox = list(source[0].search_for('x=±HALF')[0])
            source.close()
            document = {
                'blocks': [
                    {
                        'id': 'line-numbers', 'type': 'paragraph', 'page': 0,
                        'bbox': [30, 45, 65, 95], 'text': '3\n10',
                    },
                    {
                        'id': 'code', 'type': 'paragraph', 'page': 0,
                        'bbox': [65, 45, 275, 95],
                        'text': '# comment\nL, HALF = 10000.0  # x=\\pm HALF',
                        'runs': [
                            {'type': 'text', 'text': '# comment\nL, HALF = 10000.0  # '},
                            {'type': 'math', 'formula_id': 'code-math'},
                            {'type': 'text', 'text': ' '},
                        ],
                    },
                ],
                'formulas': [{
                    'id': 'code-math', 'page': 0, 'bbox': math_bbox,
                    'inline': True, 'latex': r'x=\pm HALF',
                }],
                'quality': {'warnings': []},
            }

            result = reconstruct_source_code_blocks(document, pdf)

            self.assertEqual(len(result['blocks']), 1)
            self.assertEqual(result['blocks'][0]['type'], 'code')
            self.assertEqual(result['blocks'][0]['source_layout'], 'line-numbered')
            self.assertEqual(result['blocks'][0]['lines'], [
                {'number': '3', 'text': '# comment'},
                {'number': '10', 'text': 'L, HALF = 10000.0  # x=±HALF'},
            ])
            self.assertEqual(result['formulas'], [])
            self.assertEqual(result['blocks'][0]['runs'],
                             [{'type': 'text', 'text': result['blocks'][0]['text']}])
            self.assertTrue(any('source code' in warning.lower()
                                for warning in result['quality']['warnings']))

            blocks_after_first_pass = result['blocks']
            warnings_after_first_pass = list(result['quality']['warnings'])
            second = reconstruct_source_code_blocks(result, pdf)

            self.assertIs(second['blocks'], blocks_after_first_pass)
            self.assertEqual(second['quality']['warnings'],
                             warnings_after_first_pass)

    def test_source_code_rebuild_preserves_spaces_and_section_titles(self):
        from semantic.pipeline import reconstruct_source_code_blocks
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / 'source.pdf'
            code_font = Path(r'C:\Windows\Fonts\consola.ttf')
            title_font = Path(r'C:\Windows\Fonts\simsun.ttc')
            p = fitz.open()
            page = p.new_page(width=320, height=220)
            page.insert_text((35, 60), '56', fontname='tiro', fontsize=10)
            page.insert_text(
                (70, 60), 'return x', fontname='Code', fontfile=str(code_font), fontsize=10)
            page.insert_text(
                (90, 95), '问题一（问题一求解.py）：附件读取',
                fontname='Song', fontfile=str(title_font), fontsize=10)
            page.insert_text((35, 130), '1', fontname='tiro', fontsize=10)
            page.insert_text(
                (70, 130), 'import numpy as np',
                fontname='Code', fontfile=str(code_font), fontsize=10)
            page.insert_text((35, 160), '2', fontname='tiro', fontsize=10)
            page.insert_text(
                (70, 160), 'x = 1', fontname='Code', fontfile=str(code_font), fontsize=10)
            page.insert_text(
                (150, 160), '# comment',
                fontname='Code', fontfile=str(code_font), fontsize=10)
            p.save(pdf)
            p.close()
            document = {
                'blocks': [{
                    'id': 'mixed-code', 'type': 'paragraph', 'page': 0,
                    'bbox': [30, 45, 305, 175],
                    'text': ('return x\n问题一（问题一求解.py）：附件读取\n'
                             'import numpy as np\nx = 1  # comment'),
                    'runs': [{'type': 'text', 'text':
                              ('return x\n问题一（问题一求解.py）：附件读取\n'
                               'import numpy as np\nx = 1  # comment')}],
                }],
                'formulas': [], 'quality': {'warnings': []},
            }

            result = reconstruct_source_code_blocks(document, pdf)

            self.assertEqual([block['type'] for block in result['blocks']],
                             ['code', 'heading', 'code'])
            self.assertEqual(result['blocks'][0]['lines'],
                             [{'number': '56', 'text': 'return x'}])
            self.assertEqual(result['blocks'][1]['text'],
                             '问题一（问题一求解.py）：附件读取')
            self.assertEqual(result['blocks'][2]['lines'],
                             [
                                 {'number': '1', 'text': 'import numpy as np'},
                                 {'number': '2', 'text': 'x = 1  # comment'},
                             ])

    def test_single_numbered_assignment_at_page_start_becomes_code(self):
        from semantic.pipeline import reconstruct_source_code_blocks
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / 'source.pdf'
            code_font = Path(r'C:\Windows\Fonts\consola.ttf')
            p = fitz.open()
            page = p.new_page(width=320, height=120)
            page.insert_text((35, 60), '40', fontname='tiro', fontsize=10)
            page.insert_text(
                (70, 60), 'value = np.ceil(score * 100.0) / 100.0',
                fontname='Code', fontfile=str(code_font), fontsize=10)
            p.save(pdf)
            p.close()
            document = {
                'blocks': [{
                    'id': 'page-start-line', 'type': 'paragraph', 'page': 0,
                    'bbox': [65, 45, 300, 75],
                    'text': 'value = np.ceil(score * 100.0) / 100.0',
                    'runs': [{
                        'type': 'text',
                        'text': 'value = np.ceil(score * 100.0) / 100.0',
                    }],
                }],
                'formulas': [], 'quality': {'warnings': []},
            }

            result = reconstruct_source_code_blocks(document, pdf)

            self.assertEqual(result['blocks'][0]['type'], 'code')
            self.assertEqual(result['blocks'][0]['lines'], [{
                'number': '40',
                'text': 'value = np.ceil(score * 100.0) / 100.0',
            }])

    def test_missing_formula_runtime_is_reported_as_skipped_secondary_review(self):
        import semantic.pipeline as pipeline_module
        import semantic.engines as engines_module
        with tempfile.TemporaryDirectory() as td, \
                unittest.mock.patch.dict('os.environ', {'ZHIJIAN_FORMULA_PYTHON': ''}), \
                unittest.mock.patch.object(engines_module, 'parse_pdf') as parser:
            root = Path(td)
            pdf = root / 'source.pdf'
            p = fitz.open(); p.new_page(); p.save(pdf); p.close()
            raw = {'blocks': [{'type': 'paragraph', 'page': 0, 'runs': [
                        {'type': 'math', 'formula_id': 'old'}]}],
                   'formulas': [{'id': 'old', 'page': 0, 'inline': True,
                                 'bbox': [66, 48, 220, 65], 'latex': r'x^{2}'}]}
            parser.return_value = raw
            from semantic.pipeline import convert
            result = convert(pdf, root / 'out.docx', engine='paddle', device='cpu')
            self.assertTrue(result['quality'].get('secondary_review_skipped'))
            self.assertTrue(any('交叉识别已跳过' in warning for warning in result['quality']['warnings']))
            saved = json.loads((root / 'out.semantic.json').read_text(encoding='utf-8'))
            self.assertTrue(saved['quality']['secondary_review_skipped'])


if __name__ == '__main__':
    unittest.main()
