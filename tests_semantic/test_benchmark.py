import importlib.util
import unittest


class BenchmarkTests(unittest.TestCase):
    def test_assignment_finds_global_maximum(self):
        from unittest.mock import patch
        from semantic.benchmark import match_formulas
        predictions = [{'page': 0, 'bbox': [i, 0, i + 1, 1]} for i in range(2)]
        references = [{'page': 0, 'bbox': [i, 1, i + 1, 2]} for i in range(2)]
        scores = {(0, 0): .9, (0, 1): .8, (1, 0): .8, (1, 1): .1}
        with patch('semantic.benchmark._iou', side_effect=lambda a, b: scores[(a[0], b[0])]):
            result = match_formulas(predictions, references)
        self.assertEqual([row['prediction'] for row in result], [predictions[1], predictions[0]])

    @unittest.skipUnless(__import__('shutil').which('xelatex'), 'TeX runtime not installed')
    def test_display_source_box_does_not_label_previous_paragraph(self):
        import tempfile,json,fitz
        from pathlib import Path
        from semantic.benchmark import generate_fixture
        with tempfile.TemporaryDirectory() as td:
            pdf=generate_fixture(td)
            truth=json.loads((Path(td)/'ground_truth.json').read_text(encoding='utf-8'))
            with fitz.open(pdf) as doc:
                for f in truth['formulas'][:10]:
                    if not f['inline']:
                        self.assertNotIn(f['formula_id'],doc[0].get_textbox(fitz.Rect(f['bbox'])))
                        self.assertGreater(f['bbox'][0],doc[0].rect.width*.3)
    def test_benchmark_exists(self):
        self.assertIsNotNone(importlib.util.find_spec('semantic.benchmark'))

    def test_source_groups_never_leak_across_splits(self):
        from semantic.benchmark import reference_formulas
        rows = reference_formulas()
        self.assertGreaterEqual(len(rows), 300)
        self.assertEqual(sum(bool(x['inline']) for x in rows), 150)
        groups = {}
        for x in rows:
            groups.setdefault(x['source_group'], set()).add(x['split'])
        self.assertTrue(all(len(s) == 1 for s in groups.values()))
        self.assertEqual({x['split'] for x in rows}, {'calibration', 'holdout'})

    def test_matching_is_one_to_one_and_missing_stays_missing(self):
        from semantic.benchmark import match_formulas
        gold = [{'page':0,'bbox':[0,0,100,20],'latex':'x=1','formula_id':'a'},
                {'page':0,'bbox':[0,50,100,70],'latex':'y=2','formula_id':'b'}]
        pred = [{'id':'p','page':0,'bbox':[0,0,100,20],'latex':'x=1'}]
        found = match_formulas(pred, gold)
        self.assertEqual(len(found), 2)
        self.assertIsNotNone(found[0]['prediction'])
        self.assertIsNone(found[1]['prediction'])

    def test_default_threshold_rejects_small_overlaps_and_uses_optimal_assignment(self):
        from semantic.benchmark import match_formulas
        gold = [{'page': 0, 'bbox': [0, 0, 100, 20], 'latex': 'x=1', 'formula_id': 'a'},
                {'page': 0, 'bbox': [0, 50, 100, 70], 'latex': 'y=2', 'formula_id': 'b'}]
        pred = [{'id': 'p', 'page': 0, 'bbox': [0, 0, 100, 70], 'latex': 'ambiguous'}]
        found = match_formulas(pred, gold)
        self.assertIsNone(found[0]['prediction'])
        self.assertIsNone(found[1]['prediction'])
        low_overlap = match_formulas(pred, gold, threshold=.1)
        self.assertIsNotNone(low_overlap[0]['prediction'])
        self.assertIsNone(low_overlap[1]['prediction'])


if __name__ == '__main__':
    unittest.main()
