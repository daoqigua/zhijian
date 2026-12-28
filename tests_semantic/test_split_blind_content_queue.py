from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SplitBlindContentQueueTests(unittest.TestCase):
    def test_first_pass_omits_geometry_type_and_model_hints(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            queue = root / "queue.json"
            first = root / "first.json"
            second = root / "second.json"
            queue.write_text(json.dumps({
                "schema_version": 1,
                "required_minimum": 1,
                "rows": [{
                    "review_id": "CONTENT-0001",
                    "formula_id": "FORMULA-0001",
                    "document_id": "DOC",
                    "source_group": "DOC",
                    "split": "holdout",
                    "source_sha256": "a" * 64,
                    "page": 3,
                    "bbox": [10, 20, 80, 40],
                    "inline": True,
                    "multi_line": False,
                    "blind_crop": "crop.png",
                    "source_text": "x+y",
                    "model_candidate_id": "MODEL-1",
                    "model_bbox_iou": 0.9,
                    "model_latex": r"\frac{x}{y}",
                    "reviewed": False,
                }],
            }), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(
                        ROOT / "dataset" / "scripts"
                        / "split_blind_content_queue.py"
                    ),
                    "--queue",
                    str(queue),
                    "--first-pass",
                    str(first),
                    "--second-pass",
                    str(second),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            first_row = json.loads(first.read_text(encoding="utf-8"))["rows"][0]
            for forbidden in (
                "formula_id",
                "bbox",
                "inline",
                "multi_line",
                "source_text",
                "model_candidate_id",
                "model_bbox_iou",
                "model_latex",
            ):
                self.assertNotIn(forbidden, first_row)
            self.assertEqual(first_row["page"], 3)
            self.assertEqual(first_row["blind_crop"], "crop.png")
            self.assertFalse(first_row["reviewed"])
            second_row = json.loads(second.read_text(encoding="utf-8"))["rows"][0]
            self.assertEqual(second_row["model_latex"], r"\frac{x}{y}")
            self.assertFalse(second_row["first_pass_locked"])


if __name__ == "__main__":
    unittest.main()
