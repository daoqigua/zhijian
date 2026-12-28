#!/usr/bin/env python3
"""Repair LaTeX commands whose leading backslash became a JSON escape.

Some historical annotations encoded ``\\approx``, ``\\frac``, ``\\theta``,
and similar commands as the control characters produced by JSON-style ``\\a``,
``\\f``, ``\\t`` and related escapes.  This tool restores the missing leading
backslash, preserves the previous LaTeX value in a revision record, and rejects
control characters that cannot be mapped safely.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import Counter
from pathlib import Path


CONTROL_ESCAPES = {
    "\a": r"\a",
    "\b": r"\b",
    "\t": r"\t",
    "\n": r"\n",
    "\f": r"\f",
    "\r": r"\r",
}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def repair_latex(value):
    if not isinstance(value, str):
        raise ValueError("latex must be a string")
    counts = Counter()
    repaired = []
    for character in value:
        replacement = CONTROL_ESCAPES.get(character)
        if replacement is None:
            if ord(character) < 32 or ord(character) == 127:
                raise ValueError(
                    f"unsupported control character U+{ord(character):04X}"
                )
            repaired.append(character)
            continue
        repaired.append(replacement)
        counts[ord(character)] += 1
    return "".join(repaired), counts


def repair_payload(payload, *, corrected_at):
    rows = payload.get("formulas")
    if not isinstance(rows, list):
        raise ValueError("truth payload requires a formulas list")
    existing_summary = payload.get("latex_escape_repair")
    changed = []
    character_counts = Counter()
    for row in rows:
        original = row.get("latex")
        if not isinstance(original, str):
            continue
        repaired, counts = repair_latex(original)
        if not counts:
            continue
        if "latex_escape_revision" in row:
            raise ValueError(
                f"{row.get('formula_id')}: revision history already exists"
            )
        row["latex"] = repaired
        row["latex_escape_revision"] = {
            "corrected_at": corrected_at,
            "method": "restore leading backslash before TeX command",
            "previous_latex": original,
            "previous_latex_sha256": hashlib.sha256(
                original.encode("utf-8")
            ).hexdigest(),
        }
        character_counts.update(counts)
        changed.append(row.get("formula_id"))
    if not changed and existing_summary is not None:
        return payload, []
    if changed and existing_summary is not None:
        raise ValueError(
            "payload already contains a latex_escape_repair summary; "
            "restore the pre-repair payload before adding another repair pass"
        )
    payload["latex_escape_repair"] = {
        "corrected_at": corrected_at,
        "record_count": len(changed),
        "character_counts": {
            f"U+{code:04X}": count
            for code, count in sorted(character_counts.items())
        },
        "formula_ids": changed,
        "restores_only_leading_tex_backslashes": True,
    }
    return payload, changed


def write_json_atomic(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--corrected-at",
        default="2026-11-04",
        help="ISO date recorded in each revision",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    payload = load_json(args.input)
    repaired, changed = repair_payload(
        payload,
        corrected_at=args.corrected_at,
    )
    write_json_atomic(args.output, repaired)
    print(json.dumps({
        "input": str(args.input),
        "output": str(args.output),
        "changed_record_count": len(changed),
        "character_counts": repaired["latex_escape_repair"][
            "character_counts"
        ],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
