from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import fitz
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "blind_queue_web_server", ROOT / "app/webui/server.py"
)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

from semantic import blind_queue


class BlindQueueWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.pdf_root = self.base / "dataset" / "holdout"
        self.crop_root = self.base / ".runtime" / "crops"
        self.cache_root = self.base / ".runtime" / "cache"
        self.runtime = self.base / ".runtime"
        self.pdf_root.mkdir(parents=True)
        self.crop_root.mkdir(parents=True)
        self.queue_path = self.runtime / "first-pass.json"
        self.history_path = self.runtime / "first-pass.history.jsonl"
        self.locator_path = self.runtime / "locator.json"

        source = fitz.open()
        for page_number in range(2):
            page = source.new_page()
            page.insert_text((40, 60), "source page %d" % (page_number + 1))
        self.pdf_path = self.pdf_root / "DOC1.pdf"
        source.save(self.pdf_path)
        source.close()
        self.source_sha = hashlib.sha256(self.pdf_path.read_bytes()).hexdigest()

        crop1 = self.crop_root / "CONTENT-0001.png"
        crop2 = self.crop_root / "CONTENT-0002.png"
        Image.new("RGB", (120, 44), "white").save(crop1)
        Image.new("RGB", (120, 44), "white").save(crop2)
        self.crop_bytes = crop1.read_bytes()

        rows = []
        for number, page in ((1, 0), (2, 1)):
            rows.append(
                {
                    "review_id": "CONTENT-%04d" % number,
                    "document_id": "DOC1",
                    "source_group": "DOC1",
                    "split": "holdout",
                    "source_sha256": self.source_sha,
                    "page": page,
                    "blind_crop": str(
                        Path(".runtime") / "crops" / ("CONTENT-%04d.png" % number)
                    ),
                    "source_reading": None,
                    "formula_type": None,
                    "boundary_decision": None,
                    "reviewer": None,
                    "locked_at": None,
                    "review_basis": "",
                    "reviewed": False,
                }
            )
        payload = {
            "schema_version": 1,
            "pass": "blind_first",
            "candidate_blind": True,
            "prediction_candidates_used": False,
            "model_latex_included": False,
            "model_status_included": False,
            "source_text_included": False,
            "second_pass_locked_until_first_pass_recorded": True,
            "row_count": len(rows),
            "rows": rows,
        }
        self.queue_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.locator_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "model_latex_included": False,
                    "model_status_included": False,
                    "row_count": 2,
                    "rows": [
                        {
                            "review_id": "CONTENT-0001",
                            "document_id": "DOC1",
                            "page": 0,
                            "source_bbox": [38, 48, 135, 66],
                        },
                        {
                            "review_id": "CONTENT-0002",
                            "document_id": "DOC1",
                            "page": 1,
                            "source_bbox": [38, 48, 135, 66],
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.store = blind_queue.Store(
            self.queue_path,
            project_root=self.base,
            pdf_root=self.pdf_root,
            crop_root=self.crop_root,
            cache_root=self.cache_root,
            locator_path=self.locator_path,
            history_path=self.history_path,
            dpi=100,
        )
        self.draft_store = blind_queue.DraftStore(
            self.store,
            self.runtime / "ai-review-drafts.json",
            self.runtime / "ai-review-confirmations.json",
        )

        server._blind_store = self.store
        server._blind_draft_store = self.draft_store
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server._blind_store = None
        server._blind_draft_store = None
        self.tmp.cleanup()

    def request(self, path, data=None):
        request = urllib.request.Request(
            self.url + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": server.CSRF_TOKEN,
            },
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def payload(self, **changes):
        value = {
            "action": "confirm",
            "reviewer": "reviewer-a",
            "source_reading": "x+1",
            "formula_type": "inline",
            "boundary_decision": "complete",
            "review_basis": "已对照整页与匿名裁图",
            "expected_revision": self.store.list()["revision"],
        }
        value.update(changes)
        return value

    def test_list_exposes_only_first_pass_fields(self):
        status, _headers, raw = self.request("/api/blind-queue")
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertEqual(payload["summary"]["total"], 2)
        self.assertEqual(payload["summary"]["trial_total"], 2)
        self.assertEqual(payload["summary"]["reviewed"], 0)
        self.assertEqual(payload["rows"][0]["review_id"], "CONTENT-0001")
        self.assertEqual(payload["rows"][0]["page"], 1)
        for forbidden in (
            b"document_id",
            b"source_sha256",
            b"blind_crop",
            b"model_latex",
            b"model_confidence",
            b"recognition_correct",
            str(self.base).encode(),
        ):
            self.assertNotIn(forbidden, raw)

    def test_page_and_crop_are_served_by_anonymous_id(self):
        status, headers, raw = self.request("/api/blind-queue/page/CONTENT-0001")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "image/png")
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = Image.open(io.BytesIO(raw)).size
        self.assertGreater(width, 50)
        self.assertGreater(height, 20)
        status, headers, raw = self.request("/api/blind-queue/crop/CONTENT-0001")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "image/png")
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertNotEqual(raw, self.crop_bytes)
        width, height = Image.open(io.BytesIO(raw)).size
        self.assertGreater(width, 50)
        self.assertGreater(height, 20)
        status, _headers, context = self.request(
            "/api/blind-queue/context/CONTENT-0001"
        )
        self.assertEqual(status, 200)
        self.assertEqual(context, self.crop_bytes)

    def test_save_persists_one_record_and_reloads_without_mixing(self):
        status, _headers, raw = self.request(
            "/api/blind-queue/CONTENT-0002/review",
            self.payload(source_reading="y=2"),
        )
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertTrue(result["row"]["reviewed"])
        self.assertEqual(result["row"]["review_id"], "CONTENT-0002")
        self.assertEqual(result["summary"]["reviewed"], 1)

        status, _headers, raw = self.request("/api/blind-queue")
        self.assertEqual(status, 200)
        rows = json.loads(raw)["rows"]
        self.assertFalse(rows[0]["reviewed"])
        self.assertEqual(rows[0]["source_reading"], "")
        self.assertTrue(rows[1]["reviewed"])
        self.assertEqual(rows[1]["source_reading"], "y=2")
        self.assertEqual(rows[1]["page"], 2)

        fresh = blind_queue.Store(
            self.queue_path,
            project_root=self.base,
            pdf_root=self.pdf_root,
            crop_root=self.crop_root,
            cache_root=self.cache_root,
            locator_path=self.locator_path,
            history_path=self.history_path,
        )
        persisted = fresh.list()["rows"]
        self.assertFalse(persisted[0]["reviewed"])
        self.assertEqual(persisted[1]["source_reading"], "y=2")
        history = self.history_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(history), 1)
        self.assertEqual(json.loads(history[0])["review_id"], "CONTENT-0002")

    def test_stale_revision_is_rejected_without_writing(self):
        stale = self.store.list()["revision"]
        self.assertEqual(
            self.request(
                "/api/blind-queue/CONTENT-0001/review",
                self.payload(expected_revision=stale),
            )[0],
            200,
        )
        status, _headers, raw = self.request(
            "/api/blind-queue/CONTENT-0002/review",
            self.payload(source_reading="y=2", expected_revision=stale),
        )
        self.assertEqual(status, 409, raw)
        rows = self.store.list()["rows"]
        self.assertTrue(rows[0]["reviewed"])
        self.assertFalse(rows[1]["reviewed"])

    def test_invalid_or_model_fields_do_not_write(self):
        before = self.queue_path.read_bytes()
        status, _headers, _raw = self.request(
            "/api/blind-queue/CONTENT-0001/review",
            self.payload(reviewer=""),
        )
        self.assertEqual(status, 400)
        self.assertEqual(self.queue_path.read_bytes(), before)
        status, _headers, _raw = self.request(
            "/api/blind-queue/CONTENT-0001/review",
            self.payload(model_latex="x+1"),
        )
        self.assertEqual(status, 400)
        self.assertEqual(self.queue_path.read_bytes(), before)

    def test_unable_is_recorded_but_not_complete(self):
        status, _headers, raw = self.request(
            "/api/blind-queue/CONTENT-0001/review",
            self.payload(action="unable", source_reading="x+1"),
        )
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertTrue(result["row"]["reviewed"])
        self.assertEqual(result["row"]["boundary_decision"], "unresolved")
        self.assertEqual(result["row"]["formula_type"], "unreadable")
        self.assertEqual(result["row"]["source_reading"], "")
        self.assertEqual(result["summary"]["reviewed"], 1)
        self.assertEqual(result["summary"]["complete"], 0)
        self.assertEqual(result["summary"]["unresolved"], 1)

    def test_source_hash_mismatch_blocks_page_render(self):
        self.pdf_path.write_bytes(self.pdf_path.read_bytes() + b"\n% changed")
        fresh = blind_queue.Store(
            self.queue_path,
            project_root=self.base,
            pdf_root=self.pdf_root,
            crop_root=self.crop_root,
            cache_root=self.cache_root,
            locator_path=self.locator_path,
        )
        with self.assertRaises(blind_queue.QueueConflictError):
            fresh.page_png("CONTENT-0001")

    def test_blind_page_has_csrf_and_no_model_payload(self):
        status, _headers, raw = self.request("/blind-queue.html")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn('name="csrf-token"', html)
        self.assertIn("AI 辅助草稿箱", html)
        self.assertNotIn("model_latex", html)
        status, _headers, raw = self.request("/review-drafts.js")
        self.assertEqual(status, 200)
        self.assertNotIn(b"model_latex", raw)
        self.assertNotIn(b"model_confidence", raw)
        status, _headers, raw = self.request("/review-drafts.css")
        self.assertEqual(status, 200)

    def test_ai_draft_is_separate_persistent_and_does_not_complete_strict_queue(self):
        before = self.queue_path.read_bytes()
        revision = self.draft_store.list()["revision"]
        body = {
            "review_id": "CONTENT-0001",
            "expected_revision": revision,
            "source_reading": "p_\\theta(\\mathbf{z})",
            "formula_type": "display",
            "boundary_decision": "partial",
            "note": "AI 辅助草稿，原页公式 (1.14)，待人工核对。",
        }
        status, _headers, raw = self.request("/api/ai-review-drafts/save", body)
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.queue_path.read_bytes(), before)
        listed = self.draft_store.list()
        self.assertEqual(listed["draft_count"], 1)
        self.assertEqual(listed["confirmed_count"], 0)
        self.assertEqual(listed["strict_reviewed"], 0)
        self.assertEqual(listed["rows"][0]["status"], "draft")
        fresh = blind_queue.DraftStore(
            self.store,
            self.runtime / "ai-review-drafts.json",
            self.runtime / "ai-review-confirmations.json",
        )
        self.assertEqual(fresh.list()["rows"][0]["source_reading"], body["source_reading"])

    def test_ai_confirmation_is_separate_and_requires_reviewer_and_fresh_revision(self):
        body = {
            "review_id": "CONTENT-0001",
            "source_reading": "x+1",
            "formula_type": "inline",
            "boundary_decision": "complete",
            "note": "人工已对照原页和裁图。",
            "reviewer": "reviewer-a",
        }
        revision = self.draft_store.list()["revision"]
        status, _headers, raw = self.request(
            "/api/ai-review-drafts/confirm", dict(body, expected_revision=revision)
        )
        self.assertEqual(status, 200, raw)
        listed = self.draft_store.list()
        self.assertEqual(listed["confirmed_count"], 1)
        self.assertEqual(listed["strict_reviewed"], 0)
        self.assertEqual(self.store.list()["summary"]["reviewed"], 0)
        self.assertEqual(self.store.list()["summary"]["reviewed"], 0)
        confirmation = json.loads(self.draft_store.confirmation_path.read_text(encoding="utf-8"))
        self.assertEqual(confirmation["drafts"]["CONTENT-0001"]["reviewer"], "reviewer-a")
        stale = self.draft_store.list()["revision"]
        status, _headers, raw = self.request(
            "/api/ai-review-drafts/save",
            {"review_id": "CONTENT-0002", "expected_revision": stale, "source_reading": "x", "formula_type": "inline", "boundary_decision": "complete"},
        )
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self.request(
            "/api/ai-review-drafts/confirm", dict(body, expected_revision=stale)
        )
        self.assertEqual(status, 409, raw)

    def test_ai_draft_cannot_modify_strictly_reviewed_row(self):
        strict = self.store.list()
        row = strict["rows"][0]
        body = {
            "review_id": row["review_id"],
            "expected_revision": self.draft_store.list()["revision"],
            "source_reading": "x+1",
            "formula_type": "inline",
            "boundary_decision": "complete",
            "note": "test",
        }
        self.request("/api/blind-queue/%s/review" % row["review_id"], self.payload())
        body["expected_revision"] = self.draft_store.list()["revision"]
        before = self.queue_path.read_bytes()
        status, _headers, raw = self.request("/api/ai-review-drafts/save", body)
        self.assertEqual(status, 409, raw)
        self.assertEqual(self.queue_path.read_bytes(), before)

    def test_ai_draft_rejects_confirmation_overwrite(self):
        current = self.draft_store.list()
        body = {
            "review_id": "CONTENT-0001",
            "expected_revision": current["revision"],
            "source_reading": "x+1",
            "formula_type": "inline",
            "boundary_decision": "complete",
            "note": "人工已核对。",
            "reviewer": "reviewer-a",
        }
        status, _headers, raw = self.request("/api/ai-review-drafts/confirm", body)
        self.assertEqual(status, 200, raw)
        body["expected_revision"] = self.draft_store.list()["revision"]
        status, _headers, raw = self.request("/api/ai-review-drafts/save", body)
        self.assertEqual(status, 409, raw)

    def test_quarantine_marks_only_unconfirmed_drafts_and_blocks_confirmation(self):
        revision = self.draft_store.list()["revision"]
        # Preserve an existing human confirmation and quarantine every remaining draft.
        body = {
            "review_id": "CONTENT-0001",
            "source_reading": "x+1",
            "formula_type": "inline",
            "boundary_decision": "complete",
            "note": "人工确认。",
            "reviewer": "reviewer-a",
        }
        self.assertEqual(self.request("/api/ai-review-drafts/confirm", dict(body, expected_revision=revision))[0], 200)
        revision = self.draft_store.list()["revision"]
        self.assertEqual(self.request("/api/ai-review-drafts/save", {
            "review_id": "CONTENT-0002", "expected_revision": revision,
            "source_reading": "p(x)", "formula_type": "display",
            "boundary_decision": "partial", "note": "draft"
        })[0], 200)
        revision = self.draft_store.list()["revision"]
        status, _headers, raw = self.request("/api/ai-review-drafts/quarantine", {
            "expected_revision": revision, "reason": "批量草稿未逐项以目标裁图核对，暂停重审。"
        })
        self.assertEqual(status, 200, raw)
        listed = self.draft_store.list()
        self.assertEqual(listed["confirmed_count"], 1)
        self.assertEqual(listed["rereview_count"], 1)
        row = next(item for item in listed["rows"] if item["review_id"] == "CONTENT-0002")
        self.assertTrue(row["needs_rereview"])
        self.assertEqual(row["source_reading"], "p(x)")
        status, _headers, raw = self.request("/api/ai-review-drafts/confirm", {
            "review_id": "CONTENT-0002", "expected_revision": listed["revision"],
            "source_reading": "p(x)", "formula_type": "display",
            "boundary_decision": "complete", "note": "人工看过", "reviewer": "reviewer-a"
        })
        self.assertEqual(status, 409, raw)

    def test_quarantine_unconfirmed_preserves_confirmations_and_blocks_direct_confirm(self):
        revision = self.draft_store.list()["revision"]
        confirm_body = {
            "review_id": "CONTENT-0001", "source_reading": "x+1",
            "formula_type": "inline", "boundary_decision": "complete",
            "note": "human checked", "reviewer": "reviewer-a",
        }
        self.assertEqual(self.request("/api/ai-review-drafts/confirm", dict(confirm_body, expected_revision=revision))[0], 200)
        revision = self.draft_store.list()["revision"]
        self.assertEqual(self.request("/api/ai-review-drafts/save", {
            "review_id": "CONTENT-0002", "expected_revision": revision,
            "source_reading": "N(z…", "formula_type": "display",
            "boundary_decision": "partial", "note": "truncated crop"
        })[0], 200)
        before_strict = self.queue_path.read_bytes()
        revision = self.draft_store.list()["revision"]
        status, _headers, raw = self.request("/api/ai-review-drafts/quarantine", {
            "expected_revision": revision, "reason": "spot-check found formula/crop mismatch"
        })
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.queue_path.read_bytes(), before_strict)
        listed = self.draft_store.list()
        self.assertEqual(listed["confirmed_count"], 1)
        self.assertEqual(listed["rereview_count"], 1)
        paused = next(row for row in listed["rows"] if row["review_id"] == "CONTENT-0002")
        self.assertTrue(paused["needs_rereview"])
        status, _headers, raw = self.request("/api/ai-review-drafts/confirm", dict(
            confirm_body, review_id="CONTENT-0002", expected_revision=listed["revision"]
        ))
        self.assertEqual(status, 409, raw)
        self.assertEqual(self.draft_store.list()["confirmed_count"], 1)

    def test_rereview_lock_allows_edit_save_but_requires_explicit_attestation_to_confirm(self):
        revision = self.draft_store.list()["revision"]
        draft = {
            "review_id": "CONTENT-0001", "expected_revision": revision,
            "source_reading": "old crop fragment", "formula_type": "display",
            "boundary_decision": "partial", "note": "old untrusted draft"
        }
        self.assertEqual(self.request("/api/ai-review-drafts/save", draft)[0], 200)
        revision = self.draft_store.list()["revision"]
        self.assertEqual(self.request("/api/ai-review-drafts/quarantine", {
            "expected_revision": revision, "reason": "test quarantine"
        })[0], 200)
        revision = self.draft_store.list()["revision"]
        body = dict(draft, expected_revision=revision, source_reading="visible crop only", note="retained uncertainty")
        status, _headers, raw = self.request("/api/ai-review-drafts/save", body)
        self.assertEqual(status, 200, raw)
        listed = self.draft_store.list()
        row = next(item for item in listed["rows"] if item["review_id"] == "CONTENT-0001")
        self.assertTrue(row["needs_rereview"])
        self.assertEqual(row["source_reading"], "visible crop only")
        revision = listed["revision"]
        confirmed = dict(body, expected_revision=revision, reviewer="reviewer-a")
        self.assertEqual(self.request("/api/ai-review-drafts/confirm", confirmed)[0], 409)
        confirmed["rereview_checked"] = True
        status, _headers, raw = self.request("/api/ai-review-drafts/confirm", confirmed)
        self.assertEqual(status, 200, raw)
        final = self.draft_store.list()
        row = next(item for item in final["rows"] if item["review_id"] == "CONTENT-0001")
        self.assertEqual(row["status"], "confirmed")
        self.assertEqual(final["strict_reviewed"], 0)


if __name__ == "__main__":
    unittest.main()
