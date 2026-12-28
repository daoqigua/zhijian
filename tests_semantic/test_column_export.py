"""Inspect the final Word sections, not just the source layout prediction."""
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from lxml import etree
from PIL import Image

from semantic.export import NS, export_docx
from semantic import quality


def block(page, box, text, kind='paragraph', **values):
    return dict(page=page, bbox=box, type=kind, text=text,
                provenance={'pdf_points': [612, 792]}, **values)


def paper():
    blocks = [block(0, [130, 80, 480, 110], 'Paper title', 'heading')]
    for page in range(2):
        for side, x in [('L', 50), ('R', 315)]:
            for y in (150, 280):
                blocks.append(block(page, [x, y, x + 240, y + 100],
                                    f'{page}{side}{y} ' + 'editable body text ' * 8))
    return blocks


class ColumnExportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def render(self, blocks):
        out = self.root / 'paper.docx'
        export_docx({'blocks': blocks, 'formulas': [], 'quality': {}}, out)
        with ZipFile(out) as archive:
            return etree.fromstring(archive.read('word/document.xml'))

    def test_native_columns_with_wide_table_and_title(self):
        blocks = paper()
        blocks.insert(5, block(1, [50, 40, 550, 120], '', 'table', rows=[[{'text': 'wide table'}]]))
        doc = self.render(blocks)
        sections = doc.xpath('//w:sectPr', namespaces=NS)
        self.assertEqual([s.xpath('string(w:cols/@w:num)', namespaces=NS) or '1'
                          for s in sections], ['1', '2', '1', '2'])
        self.assertTrue(all(s.xpath('w:type[@w:val="continuous"]', namespaces=NS) for s in sections[1:]))
        self.assertEqual(doc.xpath('//w:t/text()', namespaces=NS),
                         [b['text'] or 'wide table' for b in blocks])
        self.assertEqual(len(doc.xpath('//w:tbl', namespaces=NS)), 1)

    def test_single_column_and_unpaired_columns_leave_template_unchanged(self):
        for blocks in [paper()[:5], paper(), paper(), paper()]:
            if len(blocks) > 5:
                case = getattr(self, '_case', 0)
                self._case = case + 1
                for b in blocks[1:]:
                    if case == 0:
                        b['bbox'][0:3:2] = [50, 550]
                    elif case == 1 and b['bbox'][0] > 300:
                        b['bbox'][1] += 300
                        b['bbox'][3] += 300
                    elif case == 2:
                        b.pop('provenance')
            doc = self.render(blocks)
            self.assertEqual(len(doc.xpath('//w:sectPr', namespaces=NS)), 1)
            self.assertFalse(doc.xpath('//w:cols[@w:num="2"]', namespaces=NS))
            self.assertEqual(doc.xpath('string(//w:pgSz/@w:w)', namespaces=NS), '11906')

    def test_adjacent_panels_share_a_line_and_keep_caption(self):
        img = self.root / 'panel.png'
        Image.new('RGB', (100, 60), 'blue').save(img)
        blocks = paper()
        blocks[3:3] = [block(0, [x, 110, x + 112, 146], '', 'figure', image=str(img))
                       for x in [315, 435]] + [block(0, [315, 146, 550, 155], 'Figure 1. Results')]
        panel = next(b for b in blocks if b['type'] == 'figure')
        panel['caption'] = ''
        doc = self.render(blocks)
        paragraphs = doc.xpath('//w:p[w:r/w:drawing]', namespaces=NS)
        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(len(paragraphs[0].xpath('.//w:drawing', namespaces=NS)), 2)
        self.assertTrue(paragraphs[0].xpath('w:pPr/w:keepNext[not(@w:val="0")]', namespaces=NS))

    def test_known_symbols_are_shared_but_cannot_be_mutated_by_a_caller(self):
        known = quality._known_commands()
        self.assertIsInstance(known, frozenset)
        self.assertIs(quality._known_commands(), known)
        self.assertTrue(quality.validate_formula({'latex': r'\sqrt{x}'})['checks']['syntax_valid'])
        self.assertFalse(quality.validate_formula({'latex': r'\input{bad}'})['checks']['syntax_valid'])
