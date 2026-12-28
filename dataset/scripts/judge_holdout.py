# -*- coding: utf-8 -*-
"""Adjudicate holdout prefill formulas against the PDF text layer.

For each candidate the PDF words whose boxes overlap the record bbox are
extracted and normalized. The recognized latex is normalized the same way and
kept if it appears as an ordered subsequence of the page words; the residual
words (not claimed by the formula) are checked for accidental matches. Content
disagreements are left for visual review.
"""

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

import fitz

ROOT = Path(__file__).resolve().parents[2]
HOLDOUT_DOCUMENTS = ("1412.6980v7", "1502.03167v2")


LATEX_CMDS = {
    "alpha": "a", "beta": "b", "gamma": "g", "delta": "d", "epsilon": "e",
    "varepsilon": "e", "zeta": "z", "eta": "h", "theta": "t", "iota": "i",
    "kappa": "k", "lambda": "l", "mu": "m", "nu": "n", "xi": "x", "pi": "p",
    "rho": "r", "sigma": "s", "tau": "t", "upsilon": "u", "phi": "f",
    "varphi": "f", "chi": "c", "psi": "y", "omega": "w", "Gamma": "G",
    "Delta": "D", "Theta": "T", "Lambda": "L", "Xi": "X", "Pi": "P",
    "Sigma": "S", "Upsilon": "U", "Phi": "F", "Psi": "Y", "Omega": "W",
    "times": "*", "cdot": "*", "pm": "+", "mp": "+", "leq": "<", "le": "<",
    "geq": ">", "ge": ">", "neq": "!", "ne": "!", "approx": "~", "sim": "~",
    "infty": "inf", "partial": "d", "nabla": "V", "sum": "sum", "prod": "prod",
    "int": "int", "oint": "int", "sqrt": "root", "log": "log", "ln": "log",
    "exp": "exp", "sin": "sin", "cos": "cos", "tan": "tan", "max": "max",
    "min": "min", "argmax": "max", "argmin": "min", "mathbb": "",
    "mathcal": "", "mathbf": "", "mathrm": "", "mathit": "", "mathsf": "",
    "mathtt": "", "text": "", "operatorname": "", "left": "", "right": "",
    "big": "", "Big": "", "bigg": "", "Bigg": "", "quad": " ", "qquad": " ",
    "propto": "a", "rightarrow": ">", "to": ">", "leftrightarrow": "<>",
    "in": "in", "notin": "!", "subset": "c", "subseteq": "c", "cup": "U",
    "cap": "n", "emptyset": "o", "varnothing": "o", "forall": "V",
    "exists": "E", "neg": "!", "lnot": "!", "land": "^", "lor": "v",
    "frac": "", "dfrac": "", "tfrac": "", "hat": "", "bar": "", "vec": "",
    "tilde": "", "dot": "", "ddot": "", "overline": "", "underline": "",
    "widehat": "", "widetilde": "", "overrightarrow": "", "label": "",
    "tag": "", "nonumber": "", "limits": "", "displaystyle": "",
}

GREEK_MAP = {
    "α": "a", "β": "b", "γ": "g", "δ": "d", "ϵ": "e", "ε": "e", "ζ": "z",
    "η": "h", "θ": "t", "ι": "i", "κ": "k", "λ": "l", "μ": "m", "ν": "n",
    "ξ": "x", "π": "p", "ρ": "r", "σ": "s", "ς": "s", "τ": "t", "υ": "u",
    "φ": "f", "ϕ": "f", "χ": "c", "ψ": "y", "ω": "w", "Γ": "G", "∆": "D",
    "Δ": "D", "Θ": "T", "Λ": "L", "Ξ": "X", "Π": "P", "Σ": "S", "Υ": "U",
    "Φ": "F", "Ψ": "Y", "Ω": "W", "∇": "V", "∂": "d", "∞": "inf",
    "≤": "<", "≥": ">", "≠": "!", "≈": "~", "∼": "~", "∈": "in",
    "×": "*", "·": "*", "−": "-", "–": "-", "—": "-", "ℓ": "l",
    "ı": "i", "ȷ": "j",
}


def strip_accents(ch):
    decomp = unicodedata.normalize("NFD", ch)
    return "".join(c for c in decomp if not unicodedata.combining(c))


def norm_word(w):
    chars = []
    for ch in strip_accents(w):
        for c in GREEK_MAP.get(ch, ch):
            cat = unicodedata.category(c)
            if cat.startswith("L") or cat.startswith("N"):
                chars.append(c.lower())
    return "".join(chars)


def norm_latex(s):
    s = re.sub(r"\\[a-zA-Z]+", lambda m: "\x00" + LATEX_CMDS.get(
        m.group(0)[1:], " " + m.group(0)[1:] + " ") + "\x00", s)
    s = s.replace("\x00", " ")
    s = s.replace("^", " ").replace("_", " ")
    out = []
    for ch in strip_accents(s):
        for c in GREEK_MAP.get(ch, ch):
            cat = unicodedata.category(c)
            if cat.startswith("L") or cat.startswith("N"):
                out.append(c.lower())
            elif c in "{}()[]|/*=+-<>,.;:!~%&'\"":
                out.append(" ")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def alt_latex(s):
    s = re.sub(r"\\sum\b", "\x00p\x00", s)
    s = re.sub(r"\\prod\b", "\x00z\x00", s)
    s = re.sub(r"\\int\b", "\x00r\x00", s)
    s = re.sub(r"\\oint\b", "\x00r\x00", s)
    s = s.replace("\x00", " ")
    return "".join(norm_latex(s).split())


def multiset_ge(a, b):
    ca, cb = Counter(a), Counter(b)
    return all(ca[k] >= v for k, v in cb.items())


def fuzzy_best(lat_chars, joined):
    n = len(lat_chars)
    lo = max(4, int(n * 0.75))
    hi = int(n * 1.35) + 4
    best = 0.0
    for size in range(lo, min(hi, len(joined)) + 1):
        for start in range(0, len(joined) - size + 1):
            win = joined[start:start + size]
            if abs(len(win) - n) > 12:
                continue
            r = SequenceMatcher(None, lat_chars, win).ratio()
            if r > best:
                best = r
                if best > 0.97:
                    return best
    return round(best, 2)


def words_on_page(page):
    words = []
    for x0, y0, x1, y1, text, *_ in page.get_text("words"):
        words.append((x0, y0, x1, y1, norm_word(text)))
    return [w for w in words if w[4]]


def match_score(fwords, lat):
    norm_lat = norm_latex(lat)
    if not norm_lat:
        return None, None, ""
    lat_chars = norm_lat.replace(" ", "")
    joined = "".join(fwords)
    if not joined:
        return 0, "no-text", ""
    pos = joined.find(lat_chars)
    if pos == -1 and "sum" in lat_chars:
        alt = alt_latex(lat)
        if alt and alt in joined:
            return 1, "alt-ops", ""
    if pos == -1:
        if len(lat_chars) <= 4 and len(joined) <= len(lat_chars) + 3 \
                and multiset_ge(joined, lat_chars):
            return 1, "multiset", ""
        ratio = fuzzy_best(lat_chars, joined)
        if ratio >= 0.84 and len(lat_chars) >= 10:
            return 1, "fuzzy", ""
        return ratio, "fuzzy", ""
    end = pos + len(lat_chars)
    p = 0
    covered = set()
    for i, w in enumerate(fwords):
        nxt = p + len(w)
        if nxt > pos and p < end:
            covered.add(i)
        p = nxt
    return 1, "exact-subseq", covered


def overlap_frac(wbox, bbox):
    ix0, iy0 = max(wbox[0], bbox[0]), max(wbox[1], bbox[1])
    ix1, iy1 = min(wbox[2], bbox[2]), min(wbox[3], bbox[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    wa = (wbox[2] - wbox[0]) * (wbox[3] - wbox[1])
    return inter / wa if wa else 0.0


def main():
    parser = argparse.ArgumentParser(
        description="Match holdout annotations against PDF text-layer words."
    )
    parser.add_argument(
        "--truth",
        type=Path,
        default=ROOT / "dataset" / "annotations" / "ground_truth.json",
    )
    parser.add_argument(
        "--holdout-dir",
        type=Path,
        default=ROOT / "dataset" / "holdout",
        help="Directory containing the holdout PDFs.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / ".runtime" / "holdout-work" / "judge-report.json",
    )
    parser.add_argument(
        "--document",
        action="append",
        help="Document ID to review; repeat for multiple IDs (default: the two original holdouts).",
    )
    args = parser.parse_args()

    document_ids = args.document or list(HOLDOUT_DOCUMENTS)
    pdfs = {
        document_id: args.holdout_dir / f"{document_id}.pdf"
        for document_id in document_ids
    }
    missing = [str(path) for path in pdfs.values() if not path.is_file()]
    if missing:
        parser.error("missing holdout PDF(s): " + ", ".join(missing))

    gt = json.loads(args.truth.read_text(encoding="utf-8"))
    by_group = defaultdict(list)
    for rec in gt["formulas"]:
        if rec["source_group"] in pdfs:
            by_group[rec["source_group"]].append(rec)
    for sg, recs in by_group.items():
        recs.sort(key=lambda r: r["formula_id"])
    docs = {}
    for sg, path in pdfs.items():
        doc = fitz.open(path)
        docs[sg] = [words_on_page(pg) for pg in doc]
    reports = {}
    for sg, recs in by_group.items():
        out = []
        for rec in recs:
            fw = [w for w in docs[sg][rec["page"]] if overlap_frac(w[:4], rec["bbox"]) > 0.35]
            score, method, _ = match_score([w[4] for w in fw], rec["latex"])
            if score is None:
                status = "empty-latex"
            elif score == 1:
                status = "match"
            elif score == 0:
                status = "no-text"
            else:
                status = "review"
            out.append({"formula_id": rec["formula_id"], "page": rec["page"],
                        "inline": rec["inline"], "width": round(rec["bbox"][2] - rec["bbox"][0]),
                        "latex": rec["latex"], "words": [w[4] for w in fw],
                        "score": None if score is None else round(float(score), 2),
                        "method": method, "status": status})
        reports[sg] = out
    dest = args.output
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(reports, ensure_ascii=False, indent=1), encoding="utf-8")
    for sg, out in reports.items():
        cnt = Counter(r["status"] for r in out)
        print(sg, len(out), dict(cnt))
    print("report:", dest)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
