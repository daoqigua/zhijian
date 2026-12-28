"""Strict first-pass blind review store for the holdout formula queue.

The web endpoint only exposes the first-pass payload.  It never opens the
second-pass file, which is where model LaTeX, IoU and verdict fields live.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading

import fitz


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_QUEUE = (
    ROOT / ".runtime" / "holdout-content-blind-pass-strict-300-20261103.json"
)
DEFAULT_PDF_ROOT = ROOT / "dataset" / "holdout"
DEFAULT_CROP_ROOT = ROOT / ".runtime" / "holdout-content-queue-300-20261103"
DEFAULT_CACHE_ROOT = ROOT / ".runtime" / "blind-queue-web-cache"
DEFAULT_LOCATOR = (
    ROOT / ".runtime" / "holdout-content-queue-300-20261103.locator.json"
)
DEFAULT_DRAFTS = ROOT / ".runtime" / "ai-review-drafts.json"
TRIAL_TOTAL = 20
PAGE_DPI = 144
TIGHT_SCALE = 6.0
TIGHT_PADDING = 0.0
TIGHT_VERSION = 3

FORMULA_TYPES = frozenset({"inline", "display", "ambiguous", "unreadable"})
BOUNDARY_DECISIONS = frozenset(
    {"complete", "partial", "multiple_formulas", "not_a_formula", "unresolved"}
)
LOCKABLE_BOUNDARIES = frozenset({"complete", "partial", "multiple_formulas"})
MODEL_FIELDS = frozenset(
    {
        "model_latex",
        "model_status",
        "model_candidate_id",
        "model_bbox",
        "model_bbox_iou",
        "model_candidate",
        "model_confidence",
        "recognition_correct",
        "export_editable",
        "export_correct",
        "second_pass_notes",
        "first_pass_locked",
    }
)
SHA256 = re.compile(r"[0-9a-f]{64}")
DOCUMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
REVIEW_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


class QueueNotFoundError(LookupError):
    pass


class QueueConflictError(RuntimeError):
    pass


class DraftStore:
    """AI-assisted drafts, kept separate from the strict first-pass queue."""

    def __init__(self, store, path=DEFAULT_DRAFTS, confirmation_path=None):
        self.store = store
        self.path = Path(path).resolve()
        self.confirmation_path = Path(
            confirmation_path or str(self.path.with_suffix(".confirmations.json"))
        ).resolve()
        self._lock = threading.RLock()

    @staticmethod
    def _empty():
        return {"schema_version": 1, "kind": "ai_assisted_drafts", "drafts": {}}

    def _load(self, path):
        if not path.exists():
            return self._empty()
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError):
            raise ValueError("辅助复核草稿文件不是合法 JSON")
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or payload.get("kind") != "ai_assisted_drafts"
            or not isinstance(payload.get("drafts"), dict)
        ):
            raise ValueError("辅助复核草稿文件结构不正确")
        return payload

    def _source_sha256(self, review_id):
        row = self.store._row(review_id)
        self.store._source_pdf(row)
        return row["source_sha256"]

    @staticmethod
    def _clean_draft(review_id, body):
        if not isinstance(body, dict):
            raise ValueError("草稿格式不正确")
        if any(key in body for key in MODEL_FIELDS):
            raise ValueError("辅助草稿不能包含模型判定字段")
        reading = _clean_text(body.get("source_reading"), "来源读数草稿", 4000)
        note = _clean_text(body.get("note"), "草稿依据", 500, required=False)
        formula_type = body.get("formula_type")
        boundary = body.get("boundary_decision")
        if formula_type not in ("inline", "display", "ambiguous", "unreadable"):
            raise ValueError("公式类型草稿不正确")
        if boundary not in BOUNDARY_DECISIONS:
            raise ValueError("边界草稿不正确")
        if boundary == "complete" and formula_type not in ("inline", "display"):
            raise ValueError("不完整类型不能标为边界完整")
        status = body.get("status", "draft")
        if status not in ("draft", "confirmed", "unable"):
            raise ValueError("辅助复核状态不正确")
        if status == "confirmed" and (not reading or formula_type not in ("inline", "display")):
            raise ValueError("人工确认需要可读公式和明确类型")
        if status == "unable" and (formula_type != "unreadable" or boundary != "unresolved"):
            raise ValueError("无法判断记录必须保留为 unresolved")
        return {
            "review_id": review_id,
            "source_reading": reading,
            "formula_type": formula_type,
            "boundary_decision": boundary,
            "note": note,
            "status": status,
            "needs_rereview": body.get("needs_rereview") is True,
            "basis": "ai_assisted_human_confirmation" if status == "confirmed" else "ai_assisted_draft",
            "updated_at": _now(),
        }

    @staticmethod
    def _reviewer(body):
        if not isinstance(body, dict):
            raise ValueError("人工复核内容不正确")
        return _clean_text(body.get("reviewer"), "审核者", 80)

    def list(self):
        with self._lock:
            strict = self.store.list()
            source_revision = strict["revision"]
            payload = self._load(self.path)
            confirmations = self._load(self.confirmation_path)
            rows = []
            for row in strict["rows"]:
                draft = payload["drafts"].get(row["review_id"], {})
                if draft and draft.get("source_sha256") != self._source_sha256(row["review_id"]):
                    raise QueueConflictError("%s 的来源 PDF 已变化，草稿不能继续使用" % row["review_id"])
                confirmed = confirmations["drafts"].get(row["review_id"], {})
                if confirmed and confirmed.get("source_sha256") != self._source_sha256(row["review_id"]):
                    raise QueueConflictError("%s 的人工辅助复核来源已变化" % row["review_id"])
                aux_status = confirmed.get("status") or draft.get("status") or "empty"
                if draft.get("needs_rereview") is True and row["review_id"] not in confirmations["drafts"]:
                    aux_status = "needs_rereview"
                rows.append({
                    "review_id": row["review_id"],
                    "page": row["page"],
                    "strict_reviewed": row["reviewed"],
                    "status": "strict_reviewed" if row["reviewed"] else aux_status,
                    "aux_status": aux_status,
                    "source_reading": (confirmed or draft).get("source_reading", ""),
                    "formula_type": (confirmed or draft).get("formula_type", ""),
                    "boundary_decision": (confirmed or draft).get("boundary_decision", ""),
                    "note": (confirmed or draft).get("note", ""),
                    "needs_rereview": draft.get("needs_rereview") is True and row["review_id"] not in confirmations["drafts"],
                    "rereview_checked": draft.get("rereview_checked") is True,
                    "updated_at": (confirmed or draft).get("updated_at"),
                })
            return {
                "revision": self._combined_revision(source_revision, payload, confirmations),
                "total": len(rows),
                # The active review-drafts page uses this number for completed
                # blind reviews. Keep recorded rows protected from draft edits.
                "strict_reviewed": strict["summary"]["first_pass_ready"],
                "strict_recorded": strict["summary"]["reviewed"],
                "strict_follow_up": strict["summary"]["needs_follow_up"],
                "draft_count": sum(r["status"] == "draft" for r in rows),
                "rereview_count": sum(r["needs_rereview"] for r in rows),
                "confirmed_count": sum(r["status"] in ("confirmed", "unable") for r in rows),
                "rows": rows,
            }

    @staticmethod
    def _revision(payload):
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    @classmethod
    def _combined_revision(cls, strict_revision, payload, confirmations):
        value = strict_revision + cls._revision(payload) + cls._revision(confirmations)
        return hashlib.sha256(value.encode()).hexdigest()

    def save_draft(self, review_id, body, expected_revision):
        with self._lock:
            strict = self.store.record(review_id)
            if strict["row"]["reviewed"]:
                raise QueueConflictError("该记录已有严格盲审结论，不能写入辅助草稿")
            payload = self._load(self.path)
            confirmations = self._load(self.confirmation_path)
            if review_id in confirmations["drafts"]:
                raise QueueConflictError("该记录已有人工辅助复核结果，不能覆盖")
            current = self._combined_revision(strict["revision"], payload, confirmations)
            if expected_revision != current:
                raise QueueConflictError("草稿箱已被另一窗口更新，请刷新后重试")
            draft = self._clean_draft(review_id, body)
            draft["status"] = "draft"
            draft["basis"] = "ai_assisted_draft"
            draft["source_sha256"] = self._source_sha256(review_id)
            if payload["drafts"].get(review_id, {}).get("needs_rereview") is True:
                draft["needs_rereview"] = True
                draft["rereview_checked"] = bool(body.get("rereview_checked"))
                draft["quarantine_reason"] = payload["drafts"][review_id].get("quarantine_reason", "需重新核对")
            payload["drafts"][review_id] = draft
            _atomic_write(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return {"revision": self._combined_revision(strict["revision"], payload, confirmations), "draft": draft}

    def quarantine_unconfirmed(self, reason, expected_revision):
        """Mark every unconfirmed AI draft for re-review without changing user confirmations."""
        with self._lock:
            strict = self.store.list()
            payload = self._load(self.path)
            confirmations = self._load(self.confirmation_path)
            current = self._combined_revision(strict["revision"], payload, confirmations)
            if expected_revision != current:
                raise QueueConflictError("草稿箱已被另一窗口更新，请刷新后重试")
            reason = _clean_text(reason, "重审原因", 1000)
            changed = 0
            strict_rows = {row["review_id"]: row for row in strict["rows"]}
            for review_id, draft in payload["drafts"].items():
                if review_id in confirmations["drafts"]:
                    continue
                if strict_rows.get(review_id, {}).get("reviewed"):
                    continue
                if draft.get("status") != "draft":
                    continue
                draft["needs_rereview"] = True
                draft["quarantine_reason"] = reason
                draft["updated_at"] = _now()
                changed += 1
            _atomic_write(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return {
                "revision": self._combined_revision(strict["revision"], payload, confirmations),
                "quarantined": changed,
                "confirmed_preserved": len(confirmations["drafts"]),
            }

    def replace_quarantined_draft(self, review_id, body, expected_revision):
        with self._lock:
            strict = self.store.record(review_id)
            if strict["row"]["reviewed"]:
                raise QueueConflictError("该记录已有严格盲审结论，不能修改辅助草稿")
            payload = self._load(self.path)
            confirmations = self._load(self.confirmation_path)
            current = self._combined_revision(strict["revision"], payload, confirmations)
            if expected_revision != current:
                raise QueueConflictError("草稿箱已被另一窗口更新，请刷新后重试")
            prior = payload["drafts"].get(review_id, {})
            if not prior.get("needs_rereview"):
                raise QueueConflictError("只有隔离待重审草稿可以由此操作替换")
            if review_id in confirmations["drafts"]:
                raise QueueConflictError("已人工确认的记录不能覆盖")
            replacement = self._clean_draft(review_id, body)
            replacement["status"] = "draft"
            replacement["basis"] = "ai_assisted_draft_after_rereview"
            replacement["source_sha256"] = self._source_sha256(review_id)
            # A corrected candidate is still quarantined until the user checks it.
            replacement["needs_rereview"] = True
            replacement["rereview_checked"] = body.get("rereview_checked") is True
            replacement["rereview_status"] = "candidate_waiting_user_confirmation"
            replacement["rereviewed_at"] = _now()
            replacement["previous_note"] = prior.get("note", "")
            replacement["previous_reading"] = prior.get("source_reading", "")
            replacement["previous_formula_type"] = prior.get("formula_type", "")
            replacement["previous_boundary_decision"] = prior.get("boundary_decision", "")
            payload["drafts"][review_id] = replacement
            _atomic_write(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return {"revision": self._combined_revision(strict["revision"], payload, confirmations), "draft": replacement}

    def confirm(self, review_id, body, expected_revision):
        with self._lock:
            strict = self.store.record(review_id)
            if strict["row"]["reviewed"]:
                raise QueueConflictError("该记录已有严格盲审结论，不能重复确认")
            drafts = self._load(self.path)
            confirmations = self._load(self.confirmation_path)
            if expected_revision != self._combined_revision(strict["revision"], drafts, confirmations):
                raise QueueConflictError("草稿箱已被另一窗口更新，请刷新后重试")
            reviewer = self._reviewer(body)
            draft = drafts["drafts"].get(review_id, {})
            if draft.get("needs_rereview") is True and (body or {}).get("rereview_checked") is not True:
                raise QueueConflictError("这条记录已暂停；请先重新核对原页和目标裁图，并勾选复核声明")
            confirmed = self._clean_draft(review_id, dict(body, status="confirmed"))
            confirmed["source_sha256"] = self._source_sha256(review_id)
            confirmed["reviewer"] = reviewer
            confirmed["confirmed_at"] = _now()
            confirmed["basis"] = "ai_assisted_human_confirmed"
            confirmed["rereview_checked"] = (body or {}).get("rereview_checked") is True
            confirmations["drafts"][review_id] = confirmed
            _atomic_write(self.confirmation_path, json.dumps(confirmations, ensure_ascii=False, indent=2) + "\n")
            return {"revision": self._combined_revision(strict["revision"], drafts, confirmations), "confirmed": confirmed}

    def unable(self, review_id, body, expected_revision):
        with self._lock:
            strict = self.store.record(review_id)
            if strict["row"]["reviewed"]:
                raise QueueConflictError("该记录已有严格盲审结论，不能重复标记")
            drafts = self._load(self.path)
            confirmations = self._load(self.confirmation_path)
            if expected_revision != self._combined_revision(strict["revision"], drafts, confirmations):
                raise QueueConflictError("草稿箱已被另一窗口更新，请刷新后重试")
            reviewer = self._reviewer(body)
            draft = drafts["drafts"].get(review_id, {})
            if draft.get("needs_rereview") is True and (body or {}).get("rereview_checked") is not True:
                raise QueueConflictError("这条记录已暂停；请先重新核对原页和目标裁图，并勾选复核声明")
            confirmed = self._clean_draft(review_id, {
                "source_reading": "无法判断",
                "formula_type": "unreadable",
                "boundary_decision": "unresolved",
                "note": (body or {}).get("note", ""),
                "status": "unable",
            })
            confirmed["source_sha256"] = self._source_sha256(review_id)
            confirmed["reviewer"] = reviewer
            confirmed["confirmed_at"] = _now()
            confirmed["basis"] = "ai_assisted_human_unresolved"
            confirmed["rereview_checked"] = (body or {}).get("rereview_checked") is True
            confirmations["drafts"][review_id] = confirmed
            _atomic_write(self.confirmation_path, json.dumps(confirmations, ensure_ascii=False, indent=2) + "\n")
            return {"revision": self._combined_revision(strict["revision"], drafts, confirmations), "confirmed": confirmed}


def _now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _clean_text(value, label, limit, required=True):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError("%s 必须是文本" % label)
    value = value.strip()
    if len(value) > limit:
        raise ValueError("%s 最多 %d 个字符" % (label, limit))
    if required and not value:
        raise ValueError("请填写%s" % label)
    if any(ord(char) < 32 and char not in "\n\t" for char in value):
        raise ValueError("%s 含有不可见控制字符" % label)
    return value


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        dir=str(path.parent),
        prefix="." + path.name + ".",
        suffix=".tmp",
        delete=False,
    )
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _first_pass_ready(row):
    # A saved inability to read is a real decision, not a transcription.
    from dataset.scripts.unlock_blind_second_pass import _first_pass_errors
    return not _first_pass_errors(row)


def _public_row(row, index):
    return {
        "index": index,
        "review_id": row["review_id"],
        "page": int(row["page"]) + 1,
        "reviewed": row.get("reviewed") is True,
        "first_pass_ready": _first_pass_ready(row),
        "reviewer": row.get("reviewer") or "",
        "source_reading": row.get("source_reading") or "",
        "formula_type": row.get("formula_type"),
        "boundary_decision": row.get("boundary_decision"),
        "review_basis": row.get("review_basis") or "",
        "locked_at": row.get("locked_at"),
    }


def _summary(rows):
    reviewed = sum(1 for row in rows if row.get("reviewed") is True)
    ready = [_first_pass_ready(row) for row in rows]
    unresolved = sum(
        1
        for row in rows
        if row.get("reviewed") is True
        and row.get("boundary_decision") == "unresolved"
    )
    complete = sum(
        1
        for row in rows
        if row.get("reviewed") is True
        and row.get("boundary_decision") == "complete"
        and row.get("formula_type") in ("inline", "display")
        and _nonempty(row.get("source_reading"))
    )
    trial_total = min(TRIAL_TOTAL, len(rows))
    trial_reviewed = sum(
        1 for row in rows[:trial_total] if row.get("reviewed") is True
    )
    return {
        "total": len(rows),
        "reviewed": reviewed,
        "pending": len(rows) - reviewed,
        "first_pass_ready": sum(ready),
        "needs_follow_up": reviewed - sum(ready),
        "trial_ready": sum(ready[:trial_total]),
        "unresolved": unresolved,
        "complete": complete,
        "trial_total": trial_total,
        "trial_reviewed": trial_reviewed,
        "trial_pending": trial_total - trial_reviewed,
    }


class Store:
    def __init__(
        self,
        queue_path,
        *,
        project_root=ROOT,
        pdf_root=DEFAULT_PDF_ROOT,
        crop_root=DEFAULT_CROP_ROOT,
        cache_root=DEFAULT_CACHE_ROOT,
        locator_path=DEFAULT_LOCATOR,
        history_path=None,
        dpi=PAGE_DPI,
    ):
        self.queue_path = Path(queue_path).resolve()
        self.project_root = Path(project_root).resolve()
        self.pdf_root = Path(pdf_root).resolve()
        self.crop_root = Path(crop_root).resolve()
        self.cache_root = Path(cache_root).resolve()
        self.locator_path = Path(locator_path).resolve()
        self.history_path = Path(
            history_path
            if history_path is not None
            else str(self.queue_path) + ".history.jsonl"
        ).resolve()
        self.dpi = int(dpi)
        self._lock = threading.RLock()
        self._hash_cache = {}
        self._locator_cache = None
        self._locator_mtime = None

    @classmethod
    def from_env(cls):
        return cls(
            os.environ.get("ZHIJIAN_BLIND_QUEUE", str(DEFAULT_QUEUE)),
            project_root=os.environ.get("ZHIJIAN_BLIND_PROJECT_ROOT", str(ROOT)),
            pdf_root=os.environ.get("ZHIJIAN_BLIND_PDF_ROOT", str(DEFAULT_PDF_ROOT)),
            crop_root=os.environ.get("ZHIJIAN_BLIND_CROP_ROOT", str(DEFAULT_CROP_ROOT)),
            cache_root=os.environ.get("ZHIJIAN_BLIND_CACHE_ROOT", str(DEFAULT_CACHE_ROOT)),
            locator_path=os.environ.get("ZHIJIAN_BLIND_LOCATOR", str(DEFAULT_LOCATOR)),
        )

    # ---- loading ---------------------------------------------------------
    def _load(self):
        try:
            raw = self.queue_path.read_bytes()
        except FileNotFoundError:
            raise QueueNotFoundError("第一轮盲审队列文件不存在")
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError("第一轮盲审队列不是合法 JSON")
        self._validate_payload(payload)
        return payload, hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _validate_payload(payload):
        if not isinstance(payload, dict):
            raise ValueError("第一轮盲审队列格式不正确")
        if payload.get("pass") != "blind_first":
            raise ValueError("这不是第一轮盲审队列")
        expected_flags = {
            "candidate_blind": True,
            "model_latex_included": False,
            "model_status_included": False,
            "prediction_candidates_used": False,
            "second_pass_locked_until_first_pass_recorded": True,
        }
        for name, expected in expected_flags.items():
            if payload.get(name) is not expected:
                raise ValueError("第一轮盲审队列的 %s 标记不正确" % name)
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError("第一轮盲审队列没有记录")
        if payload.get("row_count") not in (None, len(rows)):
            raise ValueError("第一轮盲审队列记录数不一致")
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("第一轮盲审记录格式不正确")
            review_id = row.get("review_id")
            if not isinstance(review_id, str) or not REVIEW_ID.fullmatch(review_id):
                raise ValueError("第一轮盲审记录缺少合法匿名编号")
            if review_id in seen:
                raise ValueError("第一轮盲审队列存在重复匿名编号")
            seen.add(review_id)
            if type(row.get("page")) is not int or row["page"] < 0:
                raise ValueError("%s 的页码不正确" % review_id)
            if not isinstance(row.get("document_id"), str) or not DOCUMENT_ID.fullmatch(
                row["document_id"]
            ):
                raise ValueError("%s 的来源文档编号不正确" % review_id)
            if not isinstance(row.get("source_sha256"), str) or not SHA256.fullmatch(
                row["source_sha256"]
            ):
                raise ValueError("%s 缺少来源 PDF 哈希" % review_id)
            if not isinstance(row.get("blind_crop"), str) or not row["blind_crop"]:
                raise ValueError("%s 缺少匿名裁图" % review_id)
            leaked = sorted(MODEL_FIELDS.intersection(row))
            if leaked:
                raise ValueError("%s 第一轮记录包含模型字段" % review_id)

    def _row_map(self, payload):
        return {row["review_id"]: row for row in payload["rows"]}

    # ---- public reads ----------------------------------------------------
    def list(self):
        with self._lock:
            payload, revision = self._load()
            rows = payload["rows"]
            return {
                "schema_version": 1,
                "pass": "blind_first",
                "revision": revision,
                "trial_total": min(TRIAL_TOTAL, len(rows)),
                "summary": _summary(rows),
                "rows": [_public_row(row, index) for index, row in enumerate(rows)],
            }

    def record(self, review_id):
        payload, revision = self._load()
        rows = payload["rows"]
        for index, row in enumerate(rows):
            if row["review_id"] == review_id:
                return {
                    "revision": revision,
                    "summary": _summary(rows),
                    "row": _public_row(row, index),
                }
        raise QueueNotFoundError("找不到这条匿名审核记录")

    # ---- writes ----------------------------------------------------------
    def save(self, review_id, body):
        if not isinstance(body, dict):
            raise ValueError("审核请求格式不正确")
        leaked = sorted(MODEL_FIELDS.intersection(body))
        if leaked:
            raise ValueError("第一轮审核不能写入模型字段")
        action = body.get("action")
        if action not in ("confirm", "modify", "unable"):
            raise ValueError("审核动作必须是确认、修改或无法判断")
        reviewer = _clean_text(body.get("reviewer"), "审核者", 80)
        review_basis = _clean_text(body.get("review_basis"), "审核依据", 500)
        expected_revision = body.get("expected_revision")
        if not isinstance(expected_revision, str) or not expected_revision:
            raise ValueError("缺少队列修订号，请刷新后重试")

        with self._lock:
            payload, revision = self._load()
            original_text = self.queue_path.read_text(encoding="utf-8")
            if expected_revision != revision:
                raise QueueConflictError("队列已被另一窗口更新，请刷新后重试")
            rows = payload["rows"]
            index = next(
                (i for i, row in enumerate(rows) if row["review_id"] == review_id),
                None,
            )
            if index is None:
                raise QueueNotFoundError("找不到这条匿名审核记录")
            row = rows[index]
            original = json.dumps(row, ensure_ascii=False, sort_keys=True)

            formula_type = body.get("formula_type")
            boundary = body.get("boundary_decision")
            reading = body.get("source_reading")
            if action == "unable":
                formula_type = "unreadable"
                boundary = "unresolved"
                reading = ""
            else:
                if formula_type not in ("inline", "display", "ambiguous"):
                    raise ValueError("请选择公式类型")
                if boundary not in LOCKABLE_BOUNDARIES:
                    raise ValueError("请选择边界情况")
                reading = _clean_text(reading, "来源读数", 4000)
            if formula_type not in FORMULA_TYPES:
                raise ValueError("公式类型不正确")
            if boundary not in BOUNDARY_DECISIONS:
                raise ValueError("边界判断不正确")

            saved_at = _now()
            row.update(
                {
                    "source_reading": reading,
                    "formula_type": formula_type,
                    "boundary_decision": boundary,
                    "reviewer": reviewer,
                    "locked_at": saved_at,
                    "review_basis": review_basis,
                    "reviewed": True,
                }
            )
            if action != "unable" and not _first_pass_ready(row):
                raise ValueError("第一轮审核信息不完整，请补齐来源读数、类型和审核依据。")
            text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            _atomic_write(self.queue_path, text)

            try:
                check, new_revision = self._load()
                check_row = self._row_map(check).get(review_id)
                if (
                    check_row is None
                    or check_row.get("locked_at") != saved_at
                    or check_row.get("reviewer") != reviewer
                    or check_row.get("reviewed") is not True
                ):
                    raise RuntimeError("写入后校验失败")
            except Exception:
                _atomic_write(self.queue_path, original_text)
                raise QueueConflictError("审核保存失败，原队列未被修改")

            history = {
                "saved_at": saved_at,
                "review_id": review_id,
                "index": index,
                "action": action,
                "reviewer": reviewer,
                "before": json.loads(original),
                "after": {
                    key: row.get(key)
                    for key in (
                        "source_reading",
                        "formula_type",
                        "boundary_decision",
                        "reviewer",
                        "locked_at",
                        "review_basis",
                        "reviewed",
                    )
                },
                "previous_revision": revision,
                "revision": new_revision,
            }
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.history_path, "a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(history, ensure_ascii=False) + "\n")

            return {
                "ok": True,
                "saved_at": saved_at,
                "revision": new_revision,
                "summary": _summary(rows),
                "row": _public_row(row, index),
            }

    # ---- source assets ---------------------------------------------------
    def _row(self, review_id):
        payload, _revision = self._load()
        for row in payload["rows"]:
            if row["review_id"] == review_id:
                return row
        raise QueueNotFoundError("找不到这条匿名审核记录")

    def _source_pdf(self, row):
        document_id = row["document_id"]
        if not DOCUMENT_ID.fullmatch(document_id):
            raise QueueNotFoundError("来源文档编号不正确")
        path = (self.pdf_root / (document_id + ".pdf")).resolve()
        if not path.is_relative_to(self.pdf_root) or not path.is_file():
            raise QueueNotFoundError("来源 PDF 不存在")
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        digest = self._hash_cache.get(key)
        if digest is None:
            digest = _sha256_file(path)
            self._hash_cache[key] = digest
        if digest != row["source_sha256"]:
            raise QueueConflictError("来源 PDF 已被替换，已停止审核")
        return path

    def page_png(self, review_id):
        row = self._row(review_id)
        pdf_path = self._source_pdf(row)
        page_number = int(row["page"])
        digest = row["source_sha256"][:16]
        cache = self.cache_root / (
            "%s-p%d-%s.png" % (row["document_id"], page_number, digest)
        )
        if cache.is_file() and cache.stat().st_size:
            return cache.read_bytes()
        return self._render_png(
            pdf_path,
            page_number,
            None,
            self.dpi,
            cache,
        )

    def _render_png(self, pdf_path, page_number, clip, scale, cache):
        if cache.is_file() and cache.stat().st_size:
            return cache.read_bytes()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        try:
            document = fitz.open(str(pdf_path))
        except Exception:
            raise ValueError("无法打开来源 PDF")
        try:
            if page_number >= document.page_count:
                raise QueueNotFoundError("来源 PDF 中不存在这一页")
            page = document[page_number]
            matrix = fitz.Matrix(scale / 72.0, scale / 72.0)
            kwargs = {"alpha": False}
            if clip is not None:
                kwargs["clip"] = clip
            pixmap = page.get_pixmap(matrix=matrix, **kwargs)
            handle = tempfile.NamedTemporaryFile(
                dir=str(self.cache_root),
                prefix="." + cache.stem + ".",
                suffix=".png",
                delete=False,
            )
            temporary = Path(handle.name)
            handle.close()
            try:
                pixmap.save(str(temporary))
                os.replace(temporary, cache)
            except Exception:
                try:
                    temporary.unlink()
                except OSError:
                    pass
                raise
        finally:
            document.close()
        return cache.read_bytes()

    def _locators(self):
        try:
            stat = self.locator_path.stat()
        except FileNotFoundError:
            return {}
        if (
            self._locator_cache is not None
            and self._locator_mtime == stat.st_mtime_ns
        ):
            return self._locator_cache
        try:
            payload = json.loads(
                self.locator_path.read_text(encoding="utf-8-sig")
            )
        except (UnicodeDecodeError, ValueError):
            return {}
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if (
            not isinstance(rows, list)
            or payload.get("model_latex_included") is not False
            or payload.get("model_status_included") is not False
        ):
            return {}
        indexed = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            review_id = row.get("review_id")
            bbox = row.get("source_bbox")
            page = row.get("page")
            document_id = row.get("document_id")
            if (
                not isinstance(review_id, str)
                or not isinstance(document_id, str)
                or not DOCUMENT_ID.fullmatch(document_id)
                or type(page) is not int
                or page < 0
                or not isinstance(bbox, list)
                or len(bbox) != 4
                or not all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    for value in bbox
                )
                or bbox[2] <= bbox[0]
                or bbox[3] <= bbox[1]
            ):
                continue
            if MODEL_FIELDS.intersection(row):
                continue
            indexed[review_id] = {
                "document_id": document_id,
                "page": page,
                "source_bbox": bbox,
            }
        self._locator_cache = indexed
        self._locator_mtime = stat.st_mtime_ns
        return indexed

    def crop_png(self, review_id):
        row = self._row(review_id)
        locator = self._locators().get(review_id)
        if not locator:
            return self.context_png(review_id)
        if (
            locator["document_id"] != row["document_id"]
            or locator["page"] != row["page"]
        ):
            raise QueueConflictError("源坐标索引与盲审队列不一致")
        pdf_path = self._source_pdf(row)
        page_number = int(row["page"])
        try:
            document = fitz.open(str(pdf_path))
        except Exception:
            raise ValueError("无法打开来源 PDF")
        try:
            if page_number >= document.page_count:
                raise QueueNotFoundError("来源 PDF 中不存在这一页")
            page_rect = document[page_number].rect
        finally:
            document.close()
        x0, y0, x1, y1 = locator["source_bbox"]
        clip = fitz.Rect(
            max(page_rect.x0, x0 - TIGHT_PADDING),
            max(page_rect.y0, y0 - TIGHT_PADDING),
            min(page_rect.x1, x1 + TIGHT_PADDING),
            min(page_rect.y1, y1 + TIGHT_PADDING),
        )
        cache = self.cache_root / (
            "%s-p%d-tight-v%d-%s.png"
            % (
                row["document_id"],
                page_number,
                TIGHT_VERSION,
                hashlib.sha256(
                    json.dumps(locator["source_bbox"]).encode("ascii")
                ).hexdigest()[:12],
            )
        )
        return self._render_png(
            pdf_path,
            page_number,
            clip,
            72.0 * TIGHT_SCALE,
            cache,
        )

    def context_png(self, review_id):
        row = self._row(review_id)
        raw = row["blind_crop"]
        path = Path(raw)
        if not path.is_absolute():
            path = self.project_root / path
        path = path.resolve()
        if not path.is_relative_to(self.crop_root):
            raise QueueNotFoundError("匿名裁图路径不在允许目录内")
        if path.suffix.lower() != ".png" or not path.is_file():
            raise QueueNotFoundError("匿名裁图不存在")
        if not path.stat().st_size:
            raise QueueNotFoundError("匿名裁图为空")
        return path.read_bytes()
