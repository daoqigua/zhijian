"""Fixtures follow official PaddleX 3.7.2 result.py and DoclingDocument JSON.

Paddle parsing_res_list is already in reading order; block_order=None on tables
and images MUST NOT move those entries to the end. Docling's body is a tree of
JSON references; InlineGroup supplies its ordered formula/text children.
"""
import importlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.e = importlib.import_module("semantic.engines")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        import fitz
        doc = fitz.open()
        doc.new_page(width=600, height=800)
        self.pdf = self.work / "fixture.pdf"
        doc.save(self.pdf)
        doc.close()

    def paddle_page(self):
        # Right-column item has lower y than left-column continuation.
        return {"res": {"page_index": 0, "width": 1200, "height": 1600,
            "model_settings": {"use_doc_preprocessor": False},
            "parsing_res_list": [
                {"block_id": 0, "block_order": 1, "block_label": "text", "block_content": "Left column", "block_bbox": [20, 400, 500, 500]},
                {"block_id": 1, "block_order": None, "block_label": "table", "block_content": '<table><tr><th colspan="2">参数</th></tr><tr><td>a</td><td>1</td></tr></table>', "block_bbox": [20, 520, 500, 700]},
                {"block_id": 2, "block_order": 2, "block_label": "display_formula", "block_content": r"x^2+y^2", "block_bbox": [20, 720, 500, 800]},
                {"block_id": 3, "block_order": 3, "block_label": "text", "block_content": r"Right: \(x_i\) units.", "block_bbox": [650, 100, 1100, 200]},
                {"block_id": 4, "block_order": None, "block_label": "image", "block_content": "", "block_bbox": [650, 240, 1100, 400]},
            ]}}

    def test_paddle_preserves_reading_order_scales_bbox_and_crops(self):
        ir = self.e.normalize_paddle([self.paddle_page()], self.pdf, self.work)
        self.assertEqual([b['type'] for b in ir['blocks']], ['paragraph', 'table', 'formula', 'paragraph', 'figure'])
        self.assertEqual(ir['blocks'][0]['bbox'], [10, 200, 250, 250])
        self.assertEqual(ir['blocks'][1]['rows'][0][0], {'text': '参数', 'colspan': 2})
        self.assertEqual(ir['blocks'][1]['html'], self.paddle_page()['res']['parsing_res_list'][1]['block_content'])
        self.assertEqual([f['inline'] for f in ir['formulas']], [False, True])
        self.assertEqual(ir['blocks'][3]['runs'][1]['type'], 'math')
        self.assertEqual(ir['blocks'][3]['runs'][2]['text'], ' units.')
        self.assertTrue(all(Path(f['crop']).is_file() for f in ir['formulas']))
        self.assertTrue(Path(ir['blocks'][4]['image']).is_file())
        self.assertTrue(all(f['status'] == 'review' for f in ir['formulas']))
        self.assertEqual(ir['formulas'][0]['id'], self.e.normalize_paddle([self.paddle_page()], self.pdf, self.work)['formulas'][0]['id'])
        self.assertFalse(ir['quality']['externally_qualified'])

    def test_paddle_unknown_schema_is_explicit_failure(self):
        for value in ([{'res': {'markdown': 'hello'}}], [], [{'res': {'page_index': 0, 'width': 10, 'height': 10, 'parsing_res_list': []}}]):
            with self.subTest(value=value), self.assertRaises(self.e.EngineOutputError):
                self.e.normalize_paddle(value, self.pdf, self.work)

    def test_paddle_unrecognized_block_is_preserved_with_warning(self):
        p = self.paddle_page()
        p['res']['parsing_res_list'][0]['block_label'] = 'future_model_label'
        ir = self.e.normalize_paddle([p], self.pdf, self.work)
        self.assertEqual(ir['blocks'][0]['text'], 'Left column')
        self.assertTrue(any('future_model_label' in w for w in ir['quality']['warnings']))

    def test_page_furniture_is_retained_as_metadata_outside_reflow_blocks(self):
        page = self.paddle_page()
        decorations = [
            {'block_label': 'header', 'block_content': 'Source running header', 'block_bbox': [20, 20, 500, 45]},
            {'block_label': 'footer', 'block_content': 'Source running footer', 'block_bbox': [20, 1500, 500, 1540]},
            {'block_label': 'number', 'block_content': '1', 'block_bbox': [580, 1540, 610, 1580]}]
        page['res']['parsing_res_list'] = decorations[:1] + page['res']['parsing_res_list'] + decorations[1:]
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        self.assertEqual(len(ir['blocks']), 5)
        self.assertEqual([x['label'] for x in ir['source']['page_furniture']], ['header', 'footer', 'number'])
        self.assertEqual(ir['source']['page_furniture'][-1]['text'], '1')
        self.assertFalse(any(b.get('text') in ('1', 'Source running footer') for b in ir['blocks']))

    def test_source_formula_numbers_attach_to_nearest_overlapping_display(self):
        page = self.paddle_page()
        blocks = page['res']['parsing_res_list']
        # Numbers may precede their formula in parsing_res_list; association
        # therefore happens after the whole page is normalized.
        blocks.insert(0, {'block_label': 'formula_number', 'block_content': '(7)', 'block_bbox': [510, 740, 550, 775]})
        blocks.extend([
            {'block_label': 'display_formula', 'block_content': 'z=1', 'block_bbox': [650, 720, 1000, 800]},
            {'block_label': 'formula_number', 'block_content': '(8)', 'block_bbox': [1010, 740, 1050, 775]},
            {'block_label': 'formula_number', 'block_content': '(unmatched)', 'block_bbox': [1010, 1400, 1100, 1430]}])
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        display = [f for f in ir['formulas'] if not f['inline']]
        self.assertEqual([f['equation_number'] for f in display], ['(7)', '(8)'])
        formula_blocks = [b for b in ir['blocks'] if b['type'] == 'formula']
        self.assertEqual([b['equation_number'] for b in formula_blocks], ['(7)', '(8)'])
        self.assertTrue(all(f['equation_number_provenance']['engine'] == 'paddleocr-vl-1.6' for f in display))
        self.assertEqual(len(ir['blocks']), 6)
        self.assertTrue(any('unmatched' in w for w in ir['quality']['warnings']))

    def docling_doc(self):
        def prov(x, y):
            return [{'page_no': 1, 'bbox': {'l': x, 't': y, 'r': x+100, 'b': y-20, 'coord_origin': 'BOTTOMLEFT'}, 'charspan': [0, 3]}]
        return {'schema_name': 'DoclingDocument', 'version': '1.9.0',
            'pages': {'1': {'page_no': 1, 'size': {'width': 600, 'height': 800}}},
            'body': {'children': [{'$ref': '#/groups/0'}, {'$ref': '#/texts/3'}, {'$ref': '#/tables/0'}]},
            'groups': [{'self_ref': '#/groups/0', 'label': 'inline', 'children': [{'$ref': '#/texts/0'}, {'$ref': '#/texts/1'}, {'$ref': '#/texts/2'}]}],
            'texts': [
                {'self_ref': '#/texts/0', 'label': 'text', 'text': 'Given ', 'prov': prov(10, 700)},
                {'self_ref': '#/texts/1', 'label': 'formula', 'text': r'x_i', 'prov': prov(60, 700)},
                {'self_ref': '#/texts/2', 'label': 'text', 'text': ' units', 'prov': prov(110, 700)},
                {'self_ref': '#/texts/3', 'label': 'formula', 'text': r'E=mc^2', 'prov': prov(10, 500)}],
            'tables': [{'self_ref': '#/tables/0', 'label': 'table', 'prov': prov(10, 400), 'data': {'num_rows': 1, 'num_cols': 2, 'table_cells': [{'text': 'merged', 'start_row_offset_idx': 0, 'start_col_offset_idx': 0, 'end_row_offset_idx': 1, 'end_col_offset_idx': 2, 'row_span': 1, 'col_span': 2}]}}], 'pictures': []}

    def test_docling_reference_tree_preserves_inline_math_and_origin(self):
        ir = self.e.normalize_docling(self.docling_doc(), self.pdf, self.work)
        self.assertEqual([b['type'] for b in ir['blocks']], ['paragraph', 'formula', 'table'])
        self.assertEqual(ir['blocks'][0]['runs'][0]['text'], 'Given ')
        self.assertEqual(ir['blocks'][0]['runs'][1]['formula_id'], ir['formulas'][0]['id'])
        self.assertEqual(ir['formulas'][0]['bbox'], [60, 100, 160, 120])
        self.assertTrue(ir['formulas'][0]['inline'])
        self.assertFalse(ir['formulas'][1]['inline'])
        self.assertEqual(ir['blocks'][2]['rows'][0][0]['colspan'], 2)

    def test_docling_unknown_tree_reference_fails(self):
        d = self.docling_doc()
        d['body']['children'].append({'$ref': '#/texts/99'})
        with self.assertRaises(self.e.EngineOutputError):
            self.e.normalize_docling(d, self.pdf, self.work)

    def test_docling_empty_text_with_one_inline_child_uses_inline_representation(self):
        d = self.docling_doc()
        # Official MarkdownTextSerializer has_inline_repr requires BOTH empty
        # parent.text and exactly one InlineGroup child.
        d['texts'].append({'self_ref': '#/texts/4', 'label': 'text', 'text': '',
                           'prov': d['texts'][0]['prov'], 'children': [{'$ref': '#/groups/0'}]})
        d['body']['children'][0] = {'$ref': '#/texts/4'}
        ir = self.e.normalize_docling(d, self.pdf, self.work)
        self.assertEqual(ir['blocks'][0]['runs'][1]['type'], 'math')
        self.assertEqual(len(ir['formulas']), 2)

    def test_docling_ordinary_parent_text_and_math_precede_descendant_blocks(self):
        d = self.docling_doc()
        d['texts'].append({'self_ref': '#/texts/4', 'label': 'text', 'text': r'Let \(x_i\) be positive.',
                          'prov': d['texts'][0]['prov'], 'children': [{'$ref': '#/texts/0'}]})
        d['body']['children'][0] = {'$ref': '#/texts/4'}
        ir = self.e.normalize_docling(d, self.pdf, self.work)
        self.assertEqual([b['type'] for b in ir['blocks']], ['paragraph', 'paragraph', 'formula', 'table'])
        self.assertEqual(ir['blocks'][0]['text'], r'Let \(x_i\) be positive.')
        self.assertEqual(ir['blocks'][0]['runs'][1]['type'], 'math')
        self.assertEqual(ir['blocks'][1]['text'], 'Given ')
        self.assertEqual(len(ir['formulas']), 2)

    def test_paddle_adapter_uses_full_v16_transformers_pipeline(self):
        calls = {}
        class Pipeline:
            def __init__(inner, **kwargs):
                calls.update(kwargs)
            def predict_iter(inner, path):
                yield SimpleNamespace(json=self.paddle_page())
            def close(inner):
                calls['closed'] = True
        modules = {'paddleocr': SimpleNamespace(PaddleOCRVL=Pipeline),
                   'paddlex.inference': SimpleNamespace(load_pipeline_config=lambda name: {
                       'pipeline_name': name, 'batch_size': 64, 'SubModules': {
                       'LayoutDetection': {'batch_size': 8}, 'VLRecognition': {'batch_size': -1}}})}
        original = self.e._module
        with patch.object(self.e, '_module', side_effect=lambda name: modules[name] if name in modules else original(name)):
            ir = self.e.parse_pdf(self.pdf, self.work, 'cpu')
        self.assertEqual(calls['pipeline_version'], 'v1.6')
        self.assertEqual(calls['engine'], 'transformers')
        self.assertFalse(calls['use_queues'])
        self.assertFalse(calls['use_doc_unwarping'])
        self.assertEqual(calls['paddlex_config']['SubModules']['VLRecognition']['batch_size'], 1)
        self.assertEqual(calls['paddlex_config']['SubModules']['LayoutDetection']['engine_config']['dtype'], 'float32')
        self.assertTrue(calls['closed'])
        self.assertTrue((self.work/'paddle-page-0.json').is_file())
        self.assertEqual(len(ir['formulas']), 2)

    def test_docling_adapter_explicitly_enables_formula_enrichment(self):
        calls = {}
        backend = object()
        class Converter:
            def __init__(inner, **kwargs):
                calls.update(kwargs)
            def convert(inner, path):
                calls['source'] = path
                return SimpleNamespace(status=SimpleNamespace(value='success'), document=SimpleNamespace(export_to_dict=self.docling_doc))
        modules = {
            'docling.document_converter': SimpleNamespace(DocumentConverter=Converter, PdfFormatOption=SimpleNamespace),
            'docling.datamodel.pipeline_options': SimpleNamespace(PdfPipelineOptions=SimpleNamespace),
            'docling.datamodel.base_models': SimpleNamespace(InputFormat=SimpleNamespace(PDF='pdf'), DocumentStream=SimpleNamespace),
            'docling.backend.pypdfium2_backend': SimpleNamespace(PyPdfiumDocumentBackend=backend),
            'docling.datamodel.accelerator_options': SimpleNamespace(AcceleratorOptions=SimpleNamespace)}
        original = self.e._module
        with patch.object(self.e, '_module', side_effect=lambda name: modules[name] if name in modules else original(name)):
            ir = self.e.parse_pdf(self.pdf, self.work, 'cpu', engine='docling')
        options = calls['format_options']['pdf'].pipeline_options
        self.assertTrue(options.do_formula_enrichment)
        self.assertEqual(options.accelerator_options.device, 'cpu')
        self.assertIs(calls['format_options']['pdf'].backend, backend)
        self.assertEqual(calls['source'].name, self.pdf.name)
        self.assertEqual(calls['source'].stream.getvalue(), self.pdf.read_bytes())
        self.assertEqual(len(ir['formulas']), 2)

    def test_adapter_import_does_not_load_heavy_frameworks(self):
        import subprocess
        code = "import semantic.engines,sys;assert not any(n in sys.modules for n in ('torch','paddle','paddleocr','docling','transformers'))"
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_empty_formula_keeps_image_and_difficult_math_is_not_rewritten(self):
        page = self.paddle_page()
        page['res']['parsing_res_list'][2]['block_content'] = ''
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        self.assertEqual(ir['formulas'][0]['status'], 'image')
        self.assertTrue(Path(ir['formulas'][0]['crop']).is_file())
        difficult = r'\begin{cases}\frac{\partial^2 u}{\partial x^2} & x<0\\\boldsymbol{A}\mathbf{x}&x\ge0\end{cases}'
        page['res']['parsing_res_list'][2]['block_content'] = difficult
        self.assertEqual(self.e.normalize_paddle([page], self.pdf, self.work)['formulas'][0]['latex'], difficult)

    def test_single_dollar_math_becomes_reviewable_inline_run_and_currency_warns(self):
        page = self.paddle_page()
        page['res']['parsing_res_list'][3]['block_content'] = r'When $x_i$ increases, $y=\frac{1}{x}$ decreases. Cost $5 and $10.'
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        runs = ir['blocks'][3]['runs']
        self.assertEqual([f['latex'] for f in ir['formulas']], [r'x^2+y^2', r'x_i', r'y=\frac{1}{x}'])
        self.assertEqual(sum(r['type'] == 'math' for r in runs), 2)
        self.assertIn('Cost $5 and $10.', runs[-1]['text'])
        self.assertTrue(any('dollar' in w.lower() for w in ir['quality']['warnings']))

    def test_unclosed_dollar_latex_is_recovered_as_inline_formula(self):
        # Real defect from kaoyan_formulas_33p: the recognizer dropped the
        # closing dollar, and the raw \begin{array} source leaked into Word
        # prose. CJK punctuation bounds the formula; prose after it stays text.
        page = self.paddle_page()
        page['res']['parsing_res_list'][3]['block_content'] = (
            r')时，若行列式 $ \left|\begin{array}{cc}a & b \\ c & d\end{array}\right|≠0，'
            r'则(aX+bY,cX+dY)也服从二维正态分布.')
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        runs = ir['blocks'][3]['runs']
        math_runs = [r for r in runs if r['type'] == 'math']
        self.assertEqual(len(math_runs), 1)
        formula = next(f for f in ir['formulas'] if f['id'] == math_runs[0]['formula_id'])
        self.assertEqual(formula['latex'], r'\left|\begin{array}{cc}a & b \\ c & d\end{array}\right|≠0')
        self.assertTrue(formula['inline'])
        self.assertTrue(formula['checks']['unclosed_dollar_recovered'])
        self.assertTrue(formula['status'] == 'review')
        self.assertEqual(runs[0]['text'], ')时，若行列式 ')
        self.assertIn('，则(aX+bY,cX+dY)也服从二维正态分布.', [r['text'] for r in runs if r['type'] == 'text'])
        self.assertTrue(any('recovered' in w.lower() for w in ir['quality']['warnings']))

    def test_unclosed_dollar_without_latex_command_stays_text(self):
        page = self.paddle_page()
        page['res']['parsing_res_list'][3]['block_content'] = r'价格从 $5 涨到 10 元，利润下降.'
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        runs = ir['blocks'][3]['runs']
        self.assertEqual([r['type'] for r in runs], ['text'])
        self.assertEqual(ir['formulas'][-1]['latex'], r'x^2+y^2')  # display block only
        self.assertTrue(any('dollar' in w.lower() for w in ir['quality']['warnings']))

    def test_actual_paddle_smoke_padded_dollars_preserve_all_ten_formulas(self):
        # Minimal projection of artifacts/paddle_smoke.assets/paddle-page-0.json
        # from the real v1.6 Transformers run. Keep the actual padded model
        # output rather than relying only on hand-written unpadded math.
        inline = [
            (r'F0001：在正文中计算 $ x_{1}^{2}+y_{1}^{2}=z_{1}^{2} $，保持前后文字的正确顺序。', [136, 256, 798, 287]),
            (r'F0002：在正文中计算 $ \frac{x+1}{1+x^{2}} $，保持前后文字的正确顺序。', [134, 301, 741, 350]),
            (r'F0003：在正文中计算 $ \sqrt{1+x^{2}} $，保持前后文字的正确顺序。', [134, 367, 754, 397]),
            (r'F0004：在正文中计算 $ \int_{0}^{1}x^{2}dx=\frac{1^{3}}{3} $，保持前后文字的正确顺序。', [135, 406, 820, 469]),
            (r'F0005：在正文中计算 $ \sum_{k=1}^{1}k=\frac{1(1+1)}{2} $，保持前后文字的正确顺序。', [134, 483, 842, 553])]
        display = [
            (r' $$ \lim_{x\to0}\frac{\sin(1x)}{x}=1 $$ ', [510, 628, 679, 686]),
            (r' $$ \begin{pmatrix}1&1\\0&1+1\end{pmatrix} $$ ', [535, 778, 655, 841]),
            (r' $$ f_{1}(x)=\begin{cases}x^{2},&x\geq0\\-x,&x<0\end{cases} $$ ', [477, 937, 712, 1014]),
            (r' $$ \frac{d}{dx}\left(e^{1x}\right)=1e^{1x} $$ ', [512, 1107, 678, 1165]),
            (r' $$ \frac{1}{1+\frac{1}{x+1}} $$ ', [550, 1257, 639, 1323])]
        blocks = [{'block_label': label, 'block_content': text, 'block_bbox': bbox,
                   'block_id': i, 'block_order': i+1} for i, (label, text, bbox) in
                  enumerate([('text', text, bbox) for text, bbox in inline] +
                            [('display_formula', text, bbox) for text, bbox in display])]
        page = {'page_index': 0, 'width': 1191, 'height': 1684, 'parsing_res_list': blocks,
                'model_settings': {'use_doc_preprocessor': False}}
        ir = self.e.normalize_paddle([page], self.pdf, self.work)
        self.assertEqual(len(ir['formulas']), 10)
        self.assertEqual(sum(f['inline'] for f in ir['formulas']), 5)
        self.assertEqual(sum(not f['inline'] for f in ir['formulas']), 5)
        self.assertEqual(ir['formulas'][0]['latex'], r'x_{1}^{2}+y_{1}^{2}=z_{1}^{2}')
        for block in ir['blocks'][:5]:
            self.assertEqual(block['runs'][1]['type'], 'math')
            self.assertEqual(block['runs'][2]['text'], '，保持前后文字的正确顺序。')
        self.assertTrue(all(f['status'] == 'review' for f in ir['formulas']))
        self.assertTrue(any('dollar' in w.lower() for w in ir['quality']['warnings']))

    def test_missing_dependencies_actionable_and_diagnostics_lazy(self):
        with patch.object(self.e.importlib.util, 'find_spec', return_value=None):
            diagnostic = self.e.adapter_diagnostics()
            self.assertFalse(diagnostic['paddle']['available'])
        with patch.object(self.e.importlib, 'import_module', side_effect=ModuleNotFoundError('paddleocr')):
            with self.assertRaisesRegex(self.e.EngineUnavailableError, 'paddleocr'):
                self.e.parse_pdf(self.pdf, self.work, device='cpu')

    def test_formula_subprocess_does_not_silently_accept_empty_output(self):
        image = self.work/'image.png'
        image.write_bytes(b'fixture')
        with patch.dict('os.environ', {'ZHIJIAN_FORMULA_PYTHON': sys.executable}), patch.object(self.e.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = 'noise\nZHIJIAN_FORMULA_RESULT=' + json.dumps({'latex': r'\alpha'})
            run.return_value.stderr = ''
            self.assertEqual(self.e.recognize_formula(image, 'cpu'), r'\alpha')
            run.return_value.stdout = 'ZHIJIAN_FORMULA_RESULT={"latex":""}'
            with self.assertRaises(self.e.EngineOutputError):
                self.e.recognize_formula(image, 'cpu')


if __name__ == '__main__':
    unittest.main()
