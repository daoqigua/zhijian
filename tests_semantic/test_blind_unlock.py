from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load_script():
    path = ROOT / "dataset" / "scripts" / "unlock_blind_second_pass.py"
    spec = importlib.util.spec_from_file_location("unlock_blind_second_pass", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def first_row(review_id, **changes):
    row = {
        "review_id": review_id,
        "reviewed": True,
        "reviewer": "reviewer-a",
        "locked_at": "2026-11-04T10:00:00+08:00",
        "review_basis": "source crop inspected",
        "boundary_decision": "formula_boundary_verified",
        "source_reading": "x + 1",
        "formula_type": "inline",
    }
    row.update(changes)
    return row


def second_row(review_id):
    return {
        "review_id": review_id,
        "model_latex": "x+1",
        "recognition_correct": None,
        "export_editable": None,
        "export_correct": None,
        "reviewed": False,
        "first_pass_locked": False,
    }


class BlindUnlockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_script()

    @staticmethod
    def payloads(first_rows=None):
        first_rows = first_rows or [first_row("R1"), first_row("R2")]
        return (
            {
                "pass": "blind_first",
                "row_count": len(first_rows),
                "candidate_blind": True,
                "model_latex_included": False,
                "model_status_included": False,
                "prediction_candidates_used": False,
                "second_pass_locked_until_first_pass_recorded": True,
                "rows": first_rows,
            },
            {
                "pass": "model_second",
                "row_count": 2,
                "rows": [second_row("R1"), second_row("R2")],
            },
        )

    def test_incomplete_first_pass_cannot_unlock_second_pass(self):
        first, second = self.payloads([
            first_row("R1"),
            first_row("R2", reviewed=False),
        ])
        with self.assertRaisesRegex(ValueError, "R2: reviewed must be true"):
            self.module.unlock(
                first,
                second,
                source_first_pass="first.json",
                source_second_pass="second.json",
                unlocked_at="2026-11-04T12:00:00+08:00",
            )

    def test_complete_first_pass_unlocks_copy_without_filling_verdicts(self):
        first, second = self.payloads()
        payload = self.module.unlock(
            first,
            second,
            source_first_pass="first.json",
            source_second_pass="second.json",
            unlocked_at="2026-11-04T12:00:00+08:00",
        )
        self.assertEqual(payload["pass"], "model_second_unlocked")
        self.assertEqual(payload["row_count"], 2)
        self.assertTrue(payload["first_pass_locked"])
        self.assertTrue(all(row["first_pass_locked"] for row in payload["rows"]))
        self.assertTrue(all(
            row["recognition_correct"] is None for row in payload["rows"]
        ))
        self.assertFalse(payload["human_adjudicated"])
        self.assertFalse(payload["release_metric_ready"])
        self.assertFalse(second["rows"][0]["first_pass_locked"])

    def test_second_pass_must_not_contain_preloaded_verdicts(self):
        first, second = self.payloads()
        second["rows"][0]["recognition_correct"] = True
        second["rows"][1]["first_pass_locked"] = True
        with self.assertRaises(ValueError) as raised:
            self.module.unlock(
                first,
                second,
                source_first_pass="first.json",
                source_second_pass="second.json",
                unlocked_at="2026-11-04T12:00:00+08:00",
            )
        message = str(raised.exception)
        self.assertIn("recognition_correct must remain null", message)
        self.assertIn("first_pass_locked must be false", message)

    def test_first_pass_must_declare_blind_queue(self):
        first, second = self.payloads()
        first["candidate_blind"] = False
        first["model_latex_included"] = True
        with self.assertRaises(ValueError) as raised:
            self.module.unlock(
                first,
                second,
                source_first_pass="first.json",
                source_second_pass="second.json",
                unlocked_at="2026-11-04T12:00:00+08:00",
            )
        message = str(raised.exception)
        self.assertIn("candidate_blind must be true", message)
        self.assertIn("model_latex_included must be false", message)

    def test_timezone_and_review_identity_are_required(self):
        first, second = self.payloads()
        first["rows"][0]["locked_at"] = "2026-11-04T10:00:00"
        second["rows"][1]["review_id"] = "R3"
        with self.assertRaises(ValueError) as raised:
            self.module.unlock(
                first,
                second,
                source_first_pass="first.json",
                source_second_pass="second.json",
                unlocked_at="2026-11-04T12:00:00+08:00",
            )
        message = str(raised.exception)
        self.assertIn("locked_at requires", message)
        self.assertIn("review IDs differ", message)

    def test_cli_summarizes_errors_and_does_not_write_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = root / "first.json"
            second = root / "second.json"
            output = root / "unlocked.json"
            summary_path = root / "summary.json"
            first_payload, second_payload = self.payloads([
                first_row("R1", reviewed=False),
                first_row("R2"),
            ])
            first.write_text(json.dumps(first_payload), encoding="utf-8")
            second.write_text(json.dumps(second_payload), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(
                        ROOT / "dataset" / "scripts"
                        / "unlock_blind_second_pass.py"
                    ),
                    "--first-pass",
                    str(first),
                    "--second-pass",
                    str(second),
                    "--output",
                    str(output),
                    "--summary",
                    str(summary_path),
                    "--unlocked-at",
                    "2026-11-04T12:00:00+08:00",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 1)
            self.assertFalse(output.exists())
            summary = json.loads(result.stderr)
            self.assertGreater(summary["error_count"], 0)
            self.assertFalse(summary["output_written"])
            self.assertIn("R1: reviewed must be true", summary["first_errors"])
            public_summary = json.loads(
                summary_path.read_text(encoding="utf-8")
            )
            self.assertEqual(public_summary["status"], "blocked")
            self.assertEqual(public_summary["blind_row_count"], 2)
            self.assertEqual(public_summary["completed_count"], 1)
            self.assertEqual(public_summary["remaining_count"], 1)
            self.assertFalse(public_summary["output_written"])

    def test_public_guard_reports_blocked_unreviewed_queues(self):
        cases = {
            "blind_unlock_guard_holdout_2026-11-04.json": "CONTENT-",
            "blind_unlock_guard_ibem_2026-11-04.json": (
                "IBEM-OUTPUT-REVIEW-"
            ),
        }
        asset_root = ROOT / "docs" / "assets"
        for filename, review_prefix in cases.items():
            with self.subTest(filename=filename):
                summary = json.loads(
                    (asset_root / filename).read_text(encoding="utf-8")
                )
                self.assertEqual(summary["status"], "blocked")
                self.assertEqual(summary["blind_row_count"], 300)
                self.assertEqual(summary["completed_count"], 0)
                self.assertEqual(summary["remaining_count"], 300)
                self.assertGreater(summary["error_count"], 0)
                self.assertTrue(
                    summary["first_errors"][0].startswith(review_prefix)
                )
                self.assertFalse(summary["output_written"])
                self.assertFalse(summary["human_adjudicated"])
                self.assertFalse(summary["release_metric_ready"])


if __name__ == "__main__":
    unittest.main()
