"""Real CPU-only semantic CLI integration; no recognition models are loaded."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from lxml import etree
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'scripts' / 'semantic_convert.py'
MATH = {'m': 'http://schemas.openxmlformats.org/officeDocument/2006/math'}


class SemanticCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='semantic-cli-')
        self.base = Path(self.tmp.name)
        self.ir = self.base / 'sample.semantic.json'
        self.out = self.base / 'sample.docx'
        self.assets = self.base / 'sample.assets'
        self.assets.mkdir()
        self.crop = self.assets / 'f-1.png'
        Image.new('RGB', (120, 35), 'white').save(self.crop)
        self.document = {'schema_version': 1,
            'source': {'path': str(self.assets / 'source.pdf'), 'sha256': 'fixture', 'pages': 1},
            'blocks': [{'id': 'p-1', 'type': 'paragraph', 'page': 0, 'bbox': [10, 10, 200, 40],
                        'runs': [{'type': 'text', 'text': 'Original expression: '},
                                 {'type': 'math', 'formula_id': 'f-1'},
                                 {'type': 'text', 'text': ' follows.'}]}],
            'formulas': [{'id': 'f-1', 'page': 0, 'bbox': [50, 10, 120, 35], 'inline': True,
                          'latex': 'x', 'crop': str(self.crop), 'status': 'review',
                          'candidates': [{'engine': 'fixture', 'latex': 'x'}], 'checks': {}}],
            'quality': {}}
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')

    def tearDown(self):
        self.tmp.cleanup()

    def invoke(self, *arguments):
        result = subprocess.run([sys.executable, str(CLI), *map(str, arguments), '--json'],
            cwd=ROOT, capture_output=True, timeout=60,
            env=dict(os.environ, PYTHONIOENCODING='utf-8', CUDA_VISIBLE_DEVICES='-1'))
        stdout = result.stdout.decode('utf-8', 'replace')
        self.assertTrue(stdout.strip(), 'JSON stdout missing; stderr=' + result.stderr.decode('utf-8', 'replace'))
        data = json.loads(stdout)
        self.assertIsInstance(data, dict)
        self.assertEqual(result.returncode == 0, data['ok'], data)
        return data

    def test_review_and_reexport_persist_confirmation_and_actual_native_math(self):
        result = self.invoke('--review', self.ir, '--formula-id', 'f-1', '--latex=-x^2', '--reexport')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['route'], 'semantic')
        self.assertEqual(Path(result['out']), self.out)
        self.assertEqual(Path(result['semantic_path']), self.ir)
        persisted = json.loads(self.ir.read_text(encoding='utf-8'))
        self.assertFalse(persisted['quality']['export_stale'])
        formula = persisted['formulas'][0]
        self.assertTrue(formula['reviewed'])
        self.assertEqual(formula['status'], 'accepted')
        self.assertEqual(formula['latex'], '-x^2')
        self.assertEqual(formula['crop'], str(self.crop))
        self.assertTrue(self.crop.is_file())
        with ZipFile(self.out) as archive:
            xml = etree.fromstring(archive.read('word/document.xml'))
        native_count = len(xml.xpath('//m:oMath', namespaces=MATH))
        self.assertEqual(native_count, 1)
        self.assertEqual(result['audit']['omath'], native_count)
        self.assertEqual(result['quality']['export']['native_formulas'], native_count)
        self.assertEqual(result['quality']['grade'], 'review')
        self.assertIsNone(result['quality']['accuracy'])

    def test_keep_image_then_separate_reexport_retains_original_crop(self):
        saved = self.invoke('--review', self.ir, '--formula-id', 'f-1', '--keep-image')
        self.assertTrue(saved['ok'], saved)
        self.assertFalse(self.out.exists())
        persisted = json.loads(self.ir.read_text(encoding='utf-8'))
        self.assertTrue(persisted['formulas'][0]['reviewed'])
        self.assertEqual(persisted['formulas'][0]['status'], 'image')
        self.assertEqual(persisted['formulas'][0]['latex'], 'x')
        result = self.invoke('--review', self.ir, '--reexport')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['quality']['counts']['image'], 1)
        with ZipFile(self.out) as archive:
            xml = etree.fromstring(archive.read('word/document.xml'))
            self.assertEqual(len(xml.xpath('//m:oMath', namespaces=MATH)), 0)
            self.assertTrue(any(name.startswith('word/media/') for name in archive.namelist()))
        self.assertTrue(self.crop.is_file())
        self.assertEqual(result['quality']['grade'], 'review')

    def test_reexport_refreshes_an_unreviewed_automatic_image_status(self):
        formula = self.document['formulas'][0]
        formula.update(
            latex=r'\Theta=\arg\min_{\Theta}\frac{1}{N}\sum_{i=1}^{N}\ell(x_i,\Theta)',
            status='image', reviewed=False,
            checks={'syntax_valid': False,
                    'syntax_errors': [r'Unknown or unsafe command: \arg']})
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        result = self.invoke('--review', self.ir, '--reexport')
        self.assertTrue(result['ok'], result)
        persisted = json.loads(self.ir.read_text(encoding='utf-8'))
        formula = persisted['formulas'][0]
        self.assertEqual(formula['status'], 'review')
        self.assertTrue(formula['checks']['syntax_valid'])
        self.assertEqual(formula['checks']['syntax_errors'], [])
        self.assertEqual(result['quality']['counts']['image'], 0)
        with ZipFile(self.out) as archive:
            xml = etree.fromstring(archive.read('word/document.xml'))
        self.assertEqual(len(xml.xpath('//m:oMath', namespaces=MATH)), 1)

    def test_missing_invocation_is_structured_error_json(self):
        result = self.invoke()
        self.assertFalse(result['ok'])
        self.assertEqual(result['route'], 'semantic')
        self.assertTrue(result.get('refuse'))

    def test_missing_pdf_is_structured_error_json_without_output(self):
        result = self.invoke(self.base / 'missing.pdf', '--out', self.out, '--device', 'cpu')
        self.assertFalse(result['ok'])
        self.assertTrue(result.get('error_type'))
        self.assertFalse(self.out.exists())

    def test_missing_review_file_is_structured_error_json(self):
        result = self.invoke('--review', self.base / 'missing.semantic.json', '--reexport')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_type'], 'FileNotFoundError')

    def test_unknown_formula_rejected_without_ir_or_docx_mutation(self):
        before = self.ir.read_bytes()
        result = self.invoke('--review', self.ir, '--formula-id', 'unknown', '--latex=x', '--reexport')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_type'], 'ValueError')
        self.assertEqual(self.ir.read_bytes(), before)
        self.assertFalse(self.out.exists())


if __name__ == '__main__':
    unittest.main()
