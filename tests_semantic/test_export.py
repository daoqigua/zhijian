import importlib
import importlib.util
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree

NS = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
      'm': 'http://schemas.openxmlformats.org/officeDocument/2006/math',
      'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing'}


def png(path, width=100, height=20):
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
                     + chunk(b'IDAT', zlib.compress((b'\x00' + b'\xff\xff\xff' * width) * height)) + chunk(b'IEND', b''))


class ExportTests(unittest.TestCase):
    def test_short_label_stays_with_following_display_formula(self):
        _, xml, _ = self.export({'formulas': [{'id': 'f', 'latex': 'x=1'}],
                                 'blocks': [{'type': 'paragraph', 'text': 'F0278:'},
                                            {'type': 'formula', 'formula_id': 'f'}]})
        self.assertTrue(xml.xpath('//w:p[w:r/w:t="F0278:"]/w:pPr/w:keepNext', namespaces=NS))

    def test_label_in_text_runs_stays_with_formula(self):
        _, xml, _ = self.export({'formulas': [{'id': 'f', 'latex': 'x=1'}],
                                 'blocks': [{'type': 'paragraph', 'runs': [{'type': 'text', 'text': '公式：'}]},
                                            {'type': 'formula', 'formula_id': 'f'}]})
        self.assertTrue(xml.xpath('//w:p[w:r/w:t="公式："]/w:pPr/w:keepNext', namespaces=NS))

    def test_paragraph_with_inline_formula_is_not_treated_as_label(self):
        _, xml, _ = self.export({'formulas': [{'id': 'inline', 'latex': 'x', 'inline': True},
                                             {'id': 'display', 'latex': 'y'}],
                                 'blocks': [{'type': 'paragraph', 'text': '公式：', 'runs': [
                                     {'type': 'text', 'text': '当 '}, {'type': 'math', 'formula_id': 'inline'},
                                     {'type': 'text', 'text': ' 时：'}]},
                                            {'type': 'formula', 'formula_id': 'display'}]})
        self.assertFalse(xml.xpath('//w:p[m:oMath]/w:pPr/w:keepNext', namespaces=NS))

    def test_algorithm_paragraph_keeps_pseudocode_on_one_page(self):
        _, xml, _ = self.export({'formulas': [
            {'id': 'x', 'latex': 'x', 'inline': True},
        ], 'blocks': [{
            'type': 'paragraph',
            'text': 'Algorithm 2: Unbiased ELBO estimate\n\nData:\nx\n\nResult:\ny',
            'runs': [
                {'type': 'text', 'text': 'Algorithm 2: Unbiased ELBO estimate\n\nData:\n'},
                {'type': 'math', 'formula_id': 'x'},
                {'type': 'text', 'text': '\n\nResult:\ny'},
            ],
        }]})

        paragraph = xml.xpath('//w:body/w:p', namespaces=NS)[0]
        self.assertTrue(paragraph.xpath(
            './w:pPr/w:keepLines', namespaces=NS
        ))
        self.assertTrue(paragraph.xpath(
            './w:pPr/w:spacing[@w:line="240"][@w:lineRule="auto"]',
            namespaces=NS,
        ))

    def test_formula_manifest_points_to_saved_word_objects(self):
        result, xml, _ = self.export({'formulas': [
            {'id': 'first', 'latex': 'x', 'inline': True},
            {'id': 'second', 'latex': 'y', 'inline': False}],
            'blocks': [{'type': 'paragraph', 'runs': [{'type': 'math', 'formula_id': 'first'}]},
                       {'type': 'formula', 'formula_id': 'second'}]})
        manifest = result['formula_manifest']
        self.assertEqual([item['formula_id'] for item in manifest], ['first', 'second'])
        for item in manifest:
            self.assertEqual(item['kind'], 'native')
            self.assertEqual(len(item['paths']), 1)
            self.assertEqual(etree.QName(xml.xpath(item['paths'][0], namespaces=NS)[0]).localname, 'oMath')
        self.assertEqual(len(result['docx_sha256']), 64)

    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('semantic.export'), 'native DOCX exporter is required')
        self.exporter = importlib.import_module('semantic.export')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.crop = self.folder / 'crop.png'
        png(self.crop)

    def export(self, document, fallback=True):
        output = self.folder / 'result.docx'
        if fallback:
            with patch.object(self.exporter, '_find_pandoc', return_value=None):
                result = self.exporter.export_docx(document, output)
        else:
            result = self.exporter.export_docx(document, output)
        with ZipFile(output) as archive:
            xml = etree.fromstring(archive.read('word/document.xml'))
            styles = etree.fromstring(archive.read('word/styles.xml'))
        return result, xml, styles

    def test_native_matrix_fraction_and_inline_order_survive_fallback(self):
        result, xml, _ = self.export({'formulas': [
            {'id': 'inline', 'latex': r'\frac{x}{2}', 'inline': True},
            {'id': 'matrix', 'latex': r'\begin{pmatrix}a&b\\c&d\end{pmatrix}', 'inline': False}],
            'blocks': [{'type': 'paragraph', 'runs': [{'type': 'text', 'text': 'before'},
                       {'type': 'math', 'formula_id': 'inline'}, {'type': 'text', 'text': 'after'}]},
                       {'type': 'formula', 'formula_id': 'matrix', 'number': '(7)'}]})
        self.assertEqual(len(xml.xpath('//m:oMath', namespaces=NS)), 2)
        self.assertTrue(xml.xpath('//m:f', namespaces=NS))
        self.assertTrue(xml.xpath('//m:m', namespaces=NS))
        paragraph = xml.xpath('//w:body/w:p', namespaces=NS)[0]
        self.assertEqual([etree.QName(n).localname for n in paragraph if etree.QName(n).localname != 'pPr'], ['r', 'oMath', 'r'])
        self.assertEqual(result['equations']['native'], 2)
        self.assertEqual(result['omath'], 2)
        self.assertEqual(result['equations']['native_inline'], 1)
        self.assertTrue(any('Pandoc' in w and 'fallback' in w for w in result['warnings']))
        self.assertTrue(any('review' in w.lower() for w in result['warnings']))
        self.assertIn('(7)', ''.join(xml.xpath('//w:t/text()', namespaces=NS)))
        self.assertTrue(xml.xpath('//w:tabs/w:tab[@w:val="right"]', namespaces=NS))

    def test_invalid_formula_uses_source_crop_and_reports_actual_count(self):
        result, xml, _ = self.export({'formulas': [{'id': 'bad', 'latex': r'\madeup{x}', 'crop': str(self.crop)}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'bad'}]})
        self.assertFalse(xml.xpath('//m:oMath', namespaces=NS))
        self.assertEqual(len(xml.xpath('//w:drawing', namespaces=NS)), 1)
        self.assertEqual(result['equations']['image'], 1)
        self.assertEqual(result['equations']['native'], 0)

    def test_missing_crop_is_explicit_not_silent_loss(self):
        result, xml, _ = self.export({'formulas': [{'id': 'bad', 'latex': ''}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'bad'}]})
        self.assertEqual(result['equations']['missing'], 1)
        self.assertTrue(any('bad' in warning for warning in result['warnings']))
        self.assertIn('bad', ''.join(xml.xpath('//w:t/text()', namespaces=NS)))

    def test_academic_styles_table_rows_and_figures_are_preserved(self):
        _, xml, styles = self.export({'formulas': [], 'blocks': [
            {'type': 'heading', 'text': '标题', 'level': 2},
            {'type': 'paragraph', 'text': '正文 text'},
            {'type': 'table', 'rows': [[{'text': 'Header'}, {'text': 'H2'}],
                                     [{'text': 'a'}, {'text': 'b'}]], 'caption': 'Table 1'},
            {'type': 'figure', 'image': str(self.crop), 'caption': 'Figure 1'}]})
        self.assertEqual(len(xml.xpath('//w:tbl/w:tr', namespaces=NS)), 2)
        self.assertTrue(xml.xpath('//w:tbl/w:tr[1]/w:trPr/w:tblHeader', namespaces=NS))
        self.assertTrue(xml.xpath('//w:tbl/w:tr/w:trPr/w:cantSplit', namespaces=NS))
        self.assertTrue(xml.xpath('//w:pStyle[@w:val="Heading2"]', namespaces=NS))
        self.assertTrue(xml.xpath('//w:sectPr/w:pgSz[@w:w="11906"]', namespaces=NS))
        self.assertTrue(xml.xpath('//w:sectPr/w:pgMar[@w:left="1417"]', namespaces=NS))
        normal = styles.xpath('//w:style[@w:styleId="Normal"]', namespaces=NS)[0]
        self.assertTrue(normal.xpath('.//w:rFonts[@w:eastAsia="SimSun"][@w:ascii="Times New Roman"]', namespaces=NS))
        self.assertTrue(normal.xpath('.//w:spacing[@w:line="360"][@w:lineRule="auto"]', namespaces=NS))
        self.assertFalse(xml.xpath('//w:trHeight[@w:hRule="exact"]', namespaces=NS))
        self.assertTrue(xml.xpath('//w:t[text()="Figure 1"]', namespaces=NS))
        extent = xml.xpath('//wp:extent', namespaces=NS)[0]
        self.assertAlmostEqual(int(extent.get('cx')) / int(extent.get('cy')), 5, places=3)

    def test_data_table_uses_academic_three_line_borders(self):
        _, xml, _ = self.export({'formulas': [], 'blocks': [{
            'type': 'table',
            'rows': [
                [{'text': 'Header A'}, {'text': 'Header B'}],
                [{'text': '1'}, {'text': '2'}],
                [{'text': '3'}, {'text': '4'}],
            ],
        }]})

        table = xml.xpath('//w:tbl[.//w:t="Header A"]', namespaces=NS)[0]
        borders = table.xpath('./w:tblPr/w:tblBorders', namespaces=NS)[0]
        self.assertEqual(borders.xpath('./w:top/@w:val', namespaces=NS), ['single'])
        self.assertEqual(borders.xpath('./w:top/@w:sz', namespaces=NS), ['12'])
        self.assertEqual(borders.xpath('./w:bottom/@w:val', namespaces=NS), ['single'])
        self.assertEqual(borders.xpath('./w:bottom/@w:sz', namespaces=NS), ['12'])
        for edge in ('left', 'right', 'insideH', 'insideV'):
            self.assertEqual(
                borders.xpath('./w:%s/@w:val' % edge, namespaces=NS),
                ['none'],
            )
        header = table.xpath('./w:tr[1]/w:tc[.//w:t="Header A"]', namespaces=NS)[0]
        self.assertEqual(
            header.xpath('./w:tcPr/w:tcBorders/w:bottom/@w:sz', namespaces=NS),
            ['6'],
        )
        self.assertFalse(table.xpath('./w:tr[2]/w:tc/w:tcPr/w:tcBorders', namespaces=NS))
        self.assertTrue(table.xpath('./w:tblPr/w:tblW[@w:type="pct"][@w:w="5000"]',
                                    namespaces=NS))

    def test_merged_header_gets_one_three_line_border_and_keeps_span(self):
        _, xml, _ = self.export({'formulas': [], 'blocks': [{
            'type': 'table',
            'rows': [
                [{'text': 'Merged', 'colspan': 2}],
                [{'text': 'a'}, {'text': 'b'}],
            ],
        }]})

        table = xml.xpath('//w:tbl[.//w:t="Merged"]', namespaces=NS)[0]
        self.assertEqual(table.xpath('.//w:gridSpan/@w:val', namespaces=NS), ['2'])
        header_cells = table.xpath('./w:tr[1]/w:tc', namespaces=NS)
        self.assertEqual(len(header_cells), 1)
        self.assertEqual(
            header_cells[0].xpath(
                './w:tcPr/w:tcBorders/w:bottom/@w:val', namespaces=NS),
            ['single'],
        )

    def test_dense_table_uses_fixed_compact_layout_to_avoid_vertical_letters(self):
        headers = [
            'aero', 'bike', 'bird', 'boat', 'bottle', 'bus', 'car',
            'cat', 'chair', 'cow', 'table', 'dog', 'horse', 'mbike',
            'person', 'plant', 'sheep', 'sofa', 'train', 'tv',
        ]
        rows = [headers, [str(index) for index in range(len(headers))]]

        _, xml, _ = self.export({'formulas': [], 'blocks': [
            {'type': 'table', 'rows': [[{'text': value} for value in row]
                                         for row in rows]}]})

        self.assertTrue(xml.xpath(
            '//w:tbl/w:tblPr/w:tblLayout[@w:type="fixed"]',
            namespaces=NS,
        ))
        self.assertTrue(xml.xpath(
            '//w:tbl//w:tcPr/w:tcMar/w:left[@w:w="28"][@w:type="dxa"]',
            namespaces=NS,
        ))
        text_sizes = [
            int(value)
            for value in xml.xpath(
                '//w:tbl//w:r/w:rPr/w:sz/@w:val',
                namespaces=NS,
            )
        ]
        self.assertTrue(text_sizes)
        self.assertTrue(all(value <= 14 for value in text_sizes))

    def test_source_code_uses_numbered_compact_table_without_math(self):
        result, xml, _ = self.export({'formulas': [], 'blocks': [{
            'type': 'code',
            'lines': [
                {'number': '3', 'text': '# comment'},
                {'number': '10', 'text': 'L, HALF = 10000.0  # x=±HALF'},
            ],
        }]})

        self.assertFalse(xml.xpath('//m:oMath', namespaces=NS))
        self.assertEqual(len(xml.xpath('//w:tbl/w:tr', namespaces=NS)), 2)
        self.assertEqual(len(xml.xpath('//w:tbl/w:tblGrid/w:gridCol', namespaces=NS)), 2)
        self.assertTrue(xml.xpath(
            '//w:tbl/w:tblPr/w:tblLayout[@w:type="fixed"]', namespaces=NS))
        self.assertTrue(xml.xpath(
            '//w:tbl//w:shd[@w:fill="F3F5F7"]', namespaces=NS))
        borders = xml.xpath(
            '//w:tbl[.//w:t="# comment"]/w:tblPr/w:tblBorders', namespaces=NS)[0]
        for edge in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
            self.assertEqual(
                borders.xpath('./w:%s/@w:val' % edge, namespaces=NS), ['single'])
        fonts = {
            value for value in xml.xpath(
                '//w:tbl//w:r/w:rPr/w:rFonts/@w:ascii', namespaces=NS)
        }
        self.assertEqual(fonts, {'Consolas'})
        values = xml.xpath('//w:tbl//w:t/text()', namespaces=NS)
        self.assertEqual(values, ['3', '# comment', '10', 'L, HALF = 10000.0  # x=±HALF'])
        self.assertEqual(result['equations']['native'], 0)

    def test_pandoc_real_native_complex_formula_when_available(self):
        if not self.exporter._find_pandoc():
            self.skipTest('Pandoc not yet installed; fallback covered separately')
        result, xml, _ = self.export({'formulas': [{'id': 'complex', 'latex':
            r'\sum_{i=1}^n \frac{\partial f_i}{\partial x}=\begin{cases}x^2 & x\ge 0\\-x & x<0\end{cases}'}],
            'blocks': [{'type': 'formula', 'formula_id': 'complex'}]}, fallback=False)
        self.assertEqual(result['engine'], 'pandoc')
        self.assertTrue(xml.xpath('//m:f', namespaces=NS))
        self.assertTrue(xml.xpath('//m:m | //m:eqArr', namespaces=NS))
        self.assertEqual(result['equations']['native'], 1)
        for run in xml.xpath('//m:r[m:rPr and w:rPr]', namespaces=NS):
            self.assertLess(run.index(run.find('{'+NS['m']+'}rPr')),
                            run.index(run.find('{'+NS['w']+'}rPr')),
                            'OMML math run properties must precede Word run properties')

    def test_tall_figure_fits_printable_page_without_changing_aspect_ratio(self):
        png(self.crop, width=20, height=1000)
        _, xml, _ = self.export({'formulas': [], 'blocks': [{'type': 'figure', 'image': str(self.crop)}]})
        extent = xml.xpath('//wp:extent', namespaces=NS)[0]
        self.assertLessEqual(int(extent.get('cy')), int(9.5 * 914400))
        self.assertAlmostEqual(int(extent.get('cx')) / int(extent.get('cy')), .02, places=3)

    def test_source_number_and_merged_table_math_remain_native(self):
        result, xml, _ = self.export({'formulas': [
            {'id': 'tablemath', 'latex': 'x+1', 'inline': True},
            {'id': 'display', 'latex': 'y=2', 'equation_number': '(3.2)'}], 'blocks': [
            {'type': 'table', 'rows': [[{'text': 'Merged', 'colspan': 2}],
                                     [{'runs': [{'type': 'text', 'text': 'a='},
                                                {'type': 'math', 'formula_id': 'tablemath'}]}, {'text': 'b'}]]},
            {'type': 'formula', 'formula_id': 'display'}]})
        self.assertTrue(xml.xpath('//w:gridSpan[@w:val="2"]', namespaces=NS))
        self.assertTrue(xml.xpath('//w:tbl//m:oMath', namespaces=NS))
        self.assertTrue(xml.xpath('//w:t[contains(text(),"(3.2)")]', namespaces=NS))
        self.assertEqual(result['equations']['native'], 2)

    def test_left_list_number_is_text_beside_native_formula(self):
        result, xml, _ = self.export({'formulas': [
            {'id': 'numbered', 'latex': r'\frac{1}{x}'}], 'blocks': [
            {'type': 'formula', 'formula_id': 'numbered', 'list_number': '4.'}]})
        paragraph = xml.xpath('//w:body/w:p', namespaces=NS)[0]
        self.assertTrue(paragraph.xpath('./w:pPr/w:jc[@w:val="left"]', namespaces=NS))
        self.assertIn('4. ', ''.join(xml.xpath('.//w:t/text()', namespaces=NS)))
        self.assertNotIn('4.', ''.join(xml.xpath('.//m:t/text()', namespaces=NS)))
        self.assertEqual(result['equations']['native'], 1)

    def test_retained_image_choice_overrides_valid_latex(self):
        result, xml, _ = self.export({'formulas': [{'id': 'a', 'latex': 'x', 'status': 'image',
                                                  'reviewed': True, 'crop': str(self.crop)}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'a'}]})
        self.assertFalse(xml.xpath('//m:oMath', namespaces=NS))
        self.assertEqual(result['equations']['image'], 1)

    def test_unreferenced_formulas_are_not_lost(self):
        result, xml, _ = self.export({'formulas': [{'id': 'orphan', 'latex': 'x'}], 'blocks': []})
        self.assertEqual(result['equations']['native'], 1)
        self.assertTrue(any('orphan' in w and 'appended' in w for w in result['warnings']))

    def test_corrupt_source_crop_is_reported_without_aborting_document(self):
        self.crop.write_bytes(b'corrupt image payload')
        result, xml, _ = self.export({'formulas': [{'id': 'bad', 'latex': '', 'crop': str(self.crop)}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'bad'}]})
        self.assertEqual(result['equations']['missing'], 1)
        self.assertTrue(xml.xpath('//w:t[contains(text(),"bad")]', namespaces=NS))

    def test_partial_multiline_conversion_falls_back_entire_formula(self):
        latex = r'\begin{aligned}x&=1\\y&=' + ('z+' * 1100) + r'z\end{aligned}'
        result, xml, _ = self.export({'formulas': [{'id': 'partial', 'latex': latex, 'crop': str(self.crop)}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'partial', 'equation_number': '(8)'}]})
        self.assertFalse(xml.xpath('//m:oMath', namespaces=NS), 'partial native formulas must not replace complete source crops')
        self.assertEqual(result['equations']['native'], 0)
        self.assertEqual(result['equations']['image'], 1)
        self.assertEqual(len(xml.xpath('//w:drawing', namespaces=NS)), 1)
        self.assertTrue(xml.xpath('//w:t[contains(text(),"(8)")]', namespaces=NS))
        self.assertTrue(any('partial' in warning and 'source crop' in warning for warning in result['warnings']))

    def test_partial_multiline_without_crop_reports_missing_not_native(self):
        latex = r'\begin{aligned}x&=1\\y&=' + ('z+' * 1100) + r'z\end{aligned}'
        result, xml, _ = self.export({'formulas': [{'id': 'partial', 'latex': latex}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'partial'}]})
        self.assertFalse(xml.xpath('//m:oMath', namespaces=NS))
        self.assertEqual(result['equations']['missing'], 1)
        self.assertEqual(result['quality']['grade'], 'failed')

    def test_multiline_fallback_preserves_distinct_native_rows_and_number(self):
        result, xml, _ = self.export({'formulas': [{'id': 'rows', 'latex':
            r'\begin{aligned}x&=1\\y&=2\end{aligned}', 'crop': str(self.crop)}],
            'blocks': [{'type': 'formula', 'formula_id': 'rows', 'equation_number': '(9)'}]})
        rows = xml.xpath('//m:oMath/m:eqArr/m:e', namespaces=NS)
        self.assertEqual(len(rows), 2, 'multiline formulas need native equation-array rows, not adjacent equations')
        self.assertEqual([''.join(row.xpath('.//m:t/text()', namespaces=NS)) for row in rows], ['x=1', 'y=2'])
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(result['equations']['total'], 1)
        self.assertEqual(len(xml.xpath('//m:oMath', namespaces=NS)), 1)
        self.assertTrue(xml.xpath('//w:t[contains(text(),"(9)")]', namespaces=NS))

    def test_long_taylor_display_wraps_natively_without_losing_tokens(self):
        latex = (r'f(x)=f(x_{0})+f^{\prime}(x_{0})(x-x_{0})+'
                 r'\frac{f^{\prime \prime}(x_{0})}{2!}(x-x_{0})^{2}+\cdots+'
                 r'\frac{f^{(n)}(x_{0})}{n!}(x-x_{0})^{n}+R_{n}(x),')
        inline = {'formulas': [{'id': 'taylor', 'latex': latex, 'inline': True}],
                  'blocks': [{'type': 'paragraph', 'runs': [{'type': 'math', 'formula_id': 'taylor'}]}]}
        _, baseline, _ = self.export(inline)
        original_text = ''.join(baseline.xpath('//m:t/text()', namespaces=NS))
        document = {'formulas': [{'id': 'taylor', 'latex': latex, 'crop': str(self.crop)}],
                    'blocks': [{'type': 'formula', 'formula_id': 'taylor', 'equation_number': '(T)'}]}
        result, xml, _ = self.export(document)
        rows = xml.xpath('//m:oMath/m:eqArr/m:e', namespaces=NS)
        self.assertGreater(len(rows), 1, 'long display formulas must fit using native mathematical rows')
        self.assertEqual(''.join(xml.xpath('//m:t/text()', namespaces=NS)), original_text)
        self.assertEqual(''.join(result['display_layout']['taylor']['rows']), latex)
        self.assertEqual(document['formulas'][0]['latex'], latex)
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(len(result['formula_manifest'][0]['paths']), 1)
        self.assertEqual(len(xml.xpath(result['formula_manifest'][0]['paths'][0], namespaces=NS)), 1)
        self.assertTrue(xml.xpath('//w:t[contains(text(),"(T)")]', namespaces=NS))
        self.assertFalse(xml.xpath('//w:sz[@w:val < 24]', namespaces=NS), 'wrapping must not shrink equation font')

    def test_wrapped_list_number_is_raised_to_first_formula_row(self):
        latex = (r'f(x)=f(x_{0})+f^{\prime}(x_{0})(x-x_{0})+'
                 r'\frac{f^{\prime \prime}(x_{0})}{2!}(x-x_{0})^{2}+\cdots+'
                 r'\frac{f^{(n)}(x_{0})}{n!}(x-x_{0})^{n}+R_{n}(x),')
        result, xml, _ = self.export({'formulas': [{'id': 'f', 'latex': latex, 'list_number': '3.'}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'f'}]})
        self.assertGreater(len(result['display_layout']['f']['rows']), 1)
        self.assertTrue(xml.xpath('//w:r[w:t[contains(.,"3.")]]/w:rPr/w:position[number(@w:val)>0]', namespaces=NS))

    def test_short_display_keeps_original_native_structure(self):
        result, xml, _ = self.export({'formulas': [{'id': 'short', 'latex': r'x=\frac{a+b}{c}'}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'short'}]})
        self.assertFalse(xml.xpath('//m:eqArr', namespaces=NS))
        self.assertTrue(xml.xpath('//m:f', namespaces=NS))
        self.assertNotIn('short', result.get('display_layout', {}))

    def test_arg_min_exports_as_native_math_with_subscript_on_min(self):
        latex = r'\theta^* = \arg\min_{\theta \in \mathcal{X}} \sum_{t=1}^T f_t(\theta)'
        document = {'formulas': [{'id': 'argmin', 'latex': latex}],
                    'blocks': [{'type': 'formula', 'formula_id': 'argmin'}]}
        result, xml, _ = self.export(document, fallback=False)
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(result['equations']['image'], 0)
        self.assertEqual(document['formulas'][0]['latex'], latex)
        self.assertTrue(xml.xpath('//m:sSub[m:e/m:r/m:t="min"]/m:sub', namespaces=NS))

    def test_unreviewed_automatic_image_is_recovered_as_native_after_export_fix(self):
        latex = r'\Theta=\arg\min_{\Theta}\frac{1}{N}\sum_{i=1}^{N}\ell(x_i,\Theta)'
        result, xml, _ = self.export({'formulas': [{
            'id': 'recover', 'latex': latex, 'status': 'image',
            'reviewed': False, 'crop': str(self.crop),
            'checks': {'syntax_valid': False,
                       'syntax_errors': [r'Unknown or unsafe command: \arg']}}],
            'blocks': [{'type': 'formula', 'formula_id': 'recover'}]},
            fallback=False)
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(result['equations']['image'], 0)
        self.assertTrue(xml.xpath('//m:oMath', namespaces=NS))

    def test_long_display_with_mixed_interval_delimiter_wraps_natively(self):
        latex = (r'\|\theta_{m}-\theta_{n}\|_{\infty}\leq D_{\infty}'
                 r'\text{for any}m,n\in\{1,...,T\},\text{and}\beta_{1},\beta_{2}\in[0,1)'
                 r'\text{satisfy}\frac{\beta_{1}^{2}}{\sqrt{\beta_{2}}}<1.'
                 r'\text{Let}\alpha_{t}=\frac{\alpha}{\sqrt{t}}')
        document = {'formulas': [{'id': 'interval', 'latex': latex, 'crop': str(self.crop)}],
                    'blocks': [{'type': 'formula', 'formula_id': 'interval'}]}
        result, xml, _ = self.export(document, fallback=False)
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(result['equations']['image'], 0)
        self.assertGreater(len(result['display_layout']['interval']['rows']), 1)

    def test_wrapped_display_allows_parenthesis_inside_a_fraction_group(self):
        latex = (
            r'(\theta_{t+1,i}-\theta_{,i}^{*})^{2}=(\theta_{t,i}-\theta_{,i}^{*})^{2}'
            r'-\frac{2\alpha_{t}}{1-\beta_{1}^{t}}'
            r'(\frac{\beta_{1,t}}{\sqrt{\widehat{v}_{t,i}}}m_{t-1,i}'
            r'+(1-\frac{\beta_{1,t})}{\sqrt{\widehat{v}_{t,i}}}g_{t,i})'
            r'(\theta_{t,i}-\theta_{,i}^{*})+\alpha_{t}^{2}'
            r'(\frac{\widehat{m}_{t,i}}{\sqrt{\widehat{v}_{t,i}}})^{2}')
        result, xml, _ = self.export({'formulas': [{'id': 'grouped', 'latex': latex}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'grouped'}]},
                                    fallback=False)
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(result['equations']['image'], 0)
        self.assertGreater(len(result['display_layout']['grouped']['rows']), 1)

    def test_existing_aligned_display_within_page_width_keeps_native_rows(self):
        latex = (
            r'\begin{aligned}R(T)\leq&\frac{D^{2}}{2\alpha(1-\beta_{1})}'
            r'\sum_{i=1}^{d}\sqrt{T\widehat{v}_{T,i}}+\frac{\alpha(1+\beta_{1})G_{\infty}}'
            r'{(1-\beta_{1})\sqrt{1-\beta_{2}}(1-\gamma)^{2}}\sum_{i=1}^{d}\|g_{1:T,i}\|_{2}'
            r'+\frac{D_{\infty}^{2}}{2\alpha}\sum_{i=1}^{d}\sum_{t=1}^{t}'
            r'\frac{\beta_{1,t}}{(1-\beta_{1,t})}\sqrt{t\widehat{v}_{t,i}}\\ '
            r'\leq&\frac{D^{2}}{2\alpha(1-\beta_{1})}\sum_{i=1}^{d}\sqrt{T\widehat{v}_{T,i}}'
            r'+\frac{\alpha(1+\beta_{1})G_{\infty}}{(1-\beta_{1})\sqrt{1-\beta_{2}}(1-\gamma)^{2}}'
            r'\sum_{i=1}^{d}\|g_{1:T,i}\|_{2}\\ &+\frac{D_{\infty}^{2}G_{\infty}\sqrt{1-\beta_{2}}}{2\alpha}'
            r'\sum_{i=1}^{d}\sum_{t=1}^{t}\frac{\beta_{1,t}}{(1-\beta_{1,t})}\sqrt{t}\end{aligned}')
        result, xml, _ = self.export({'formulas': [{'id': 'aligned', 'latex': latex}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'aligned'}]},
                                    fallback=False)
        self.assertEqual(result['equations']['native'], 1)
        self.assertEqual(result['equations']['image'], 0)
        self.assertEqual(len(xml.xpath('//m:eqArr/m:e', namespaces=NS)), 3)

    def test_unsplittable_wide_display_uses_bounded_source_crop_with_warning(self):
        latex = r'\frac{' + 'x' * 180 + '}{y}'
        result, xml, _ = self.export({'formulas': [{'id': 'wide', 'latex': latex, 'crop': str(self.crop)}],
                                     'blocks': [{'type': 'formula', 'formula_id': 'wide'}]})
        self.assertFalse(xml.xpath('//m:oMath', namespaces=NS))
        self.assertEqual(result['equations']['image'], 1)
        self.assertTrue(any('wide' in warning and 'width' in warning.lower() for warning in result['warnings']))
        self.assertEqual(result['display_layout']['wide']['method'], 'source_crop')
        extent = xml.xpath('//wp:extent', namespaces=NS)[0]
        self.assertLessEqual(int(extent.get('cx')), 16 * 360000)

    def test_pandoc_unsupported_over_fraction_uses_complete_warned_native_fallback(self):
        if not self.exporter._find_pandoc():
            self.skipTest('Pandoc not installed')
        for latex, numerator in [(r'x+15\over{1+x^{2}}', 'x+15'), (r'x+25\over1+x^{2}', 'x+25')]:
            with self.subTest(latex=latex):
                document = {'formulas': [{'id': 'over', 'latex': latex, 'crop': str(self.crop)}],
                            'blocks': [{'type': 'formula', 'formula_id': 'over'}]}
                result, xml, _ = self.export(document, fallback=False)
                self.assertEqual(result['equations']['native'], 1)
                self.assertEqual(result['equations']['image'], 0)
                self.assertEqual(''.join(xml.xpath('//m:f/m:num//m:t/text()', namespaces=NS)), numerator)
                self.assertEqual(''.join(xml.xpath('//m:f/m:den//m:t/text()', namespaces=NS)), '1+x2')
                self.assertTrue(xml.xpath('//m:f/m:den//m:sSup', namespaces=NS))
                self.assertTrue(any('over' in warning and 'fallback' in warning.lower() for warning in result['warnings']))
                self.assertEqual(document['formulas'][0]['latex'], latex)
                self.assertFalse(result['accuracy_proven'])


if __name__ == '__main__':
    unittest.main()
