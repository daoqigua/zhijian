#!/usr/bin/env python3
"""Inventory formula environments in source TeX without promoting truth.

This parser is deliberately conservative: it keeps original TeX, reports
nested display environments, labels, tags, line counts, and malformed source.
It does not compile LaTeX, expand macros, locate page coordinates, or compare
with converter output. Those are separate review steps.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


DISPLAY_ENVIRONMENTS = (
    "equation",
    "equation*",
    "align",
    "align*",
    "aligned",
    "flalign",
    "flalign*",
    "gather",
    "gather*",
    "multline",
    "multline*",
    "eqnarray",
    "eqnarray*",
    "displaymath",
    "math",
)
OUTER_ENVIRONMENTS = frozenset({
    "equation",
    "equation*",
    "align",
    "align*",
    "flalign",
    "flalign*",
    "gather",
    "gather*",
    "multline",
    "multline*",
    "eqnarray",
    "eqnarray*",
    "displaymath",
    "math",
})
BEGIN = re.compile(r"\\(begin|end)\s*\{([^{}]+)\}")
LABEL = re.compile(r"\\label\s*\{([^{}]+)\}")
TAG = re.compile(r"\\tag\*?\s*\{([^{}]+)\}")
MACRO_OPENERS = {
    "\\be": ("equation", "\\ee"),
    "\\bea": ("align", "\\eea"),
    "\\bean": ("align*", "\\eean"),
}
MACRO_DEFINITION = re.compile(
    r"\\(?:newcommand|def)\s*"
    r"\{(be|bea|bean)\}\s*"
    r"(?:#1)?\s*"
    r"\{\\begin\{(equation|align|align\*)\}\}"
    r"|\\def\s*(be|bea|bean)\s*#1"
    r"\s*\\ee(?:a|an|n)?\s*"
    r"\{\\begin\{(equation|align|align\*)\}\}"
)


def _line_number(text, offset):
    return text.count("\n", 0, offset) + 1


def _strip_comments_keep_newlines(text):
    result = []
    for line in text.splitlines(keepends=True):
        index = 0
        while index < len(line) and line[index] in " \t":
            index += 1
        if index < len(line) and line[index] == "%":
            result.append("\n" if line.endswith("\n") else "")
        else:
            result.append(line)
    return "".join(result)


def _count_top_level_rows(body, environment):
    if environment not in {
        "align",
        "align*",
        "flalign",
        "flalign*",
        "gather",
        "gather*",
        "eqnarray",
        "eqnarray*",
        "aligned",
    }:
        return 1
    depth = 0
    rows = 1
    index = 0
    while index < len(body):
        match = BEGIN.match(body, index)
        if match:
            if match.group(1) == "begin":
                depth += 1
            elif depth > 0:
                depth -= 1
            index = match.end()
            continue
        if body.startswith("\\\\", index) and depth == 0:
            rows += 1
            index += 2
            continue
        index += 1
    return rows


def _macro_environments(cleaned, known_macro_names, aliases=()):
    """Return macro-delimited display environments without expanding macros.

    Project source archives often define shorthand macros such as
    ``\\bea ... \\eea``.  These are real display environments after macro
    expansion, but they are invisible to a parser that only searches for
    ``\\begin``.  Preserve the original source and flag the evidence kind.
    """
    matches = []
    pattern = re.compile(
        r"\\(bea|bean|be)(?![A-Za-z])(.*?)\\(eea|eean|ee)(?![A-Za-z])",
        re.DOTALL,
    )
    for match in pattern.finditer(cleaned):
        opener = f"\\{match.group(1)}"
        closer = f"\\{match.group(3)}"
        definition = known_macro_names.get(opener)
        if definition is None:
            for alias, alias_definition in aliases:
                if match.start() <= alias < match.end():
                    definition = alias_definition
                    break
        if definition is None:
            continue
        expected_environment, expected_closer = definition
        if closer != expected_closer:
            continue
        body = match.group(2)
        matches.append({
            "start": match.start(),
            "body_start": match.end() - len(closer) - len(body),
            "body_end": match.end() - len(closer),
            "end": match.end(),
            "environment": expected_environment,
            "macro_opener": opener,
            "macro_closer": closer,
        })
    return matches


def _known_macro_openers(cleaned):
    """Recognize project-local shorthand definitions without executing TeX."""
    output = {}
    for match in MACRO_DEFINITION.finditer(cleaned):
        name = match.group(1) or match.group(3)
        environment = match.group(2) or match.group(4)
        if name is None or environment is None:
            continue
        opener = f"\\{name}"
        closer = {
            "be": "\\ee",
            "bea": "\\eea",
            "bean": "\\eean",
        }[name]
        output[opener] = (environment, closer)
    if "\\bea" not in output and re.search(
        r"\\def\s*\\bea\s*#1\s*\\eea\s*",
        cleaned,
    ):
        output["\\bea"] = ("align", "\\eea")
    if "\\be" not in output and re.search(
        r"\\newcommand\s*\{\\be\}\s*\{\\begin\{equation\}\}",
        cleaned,
    ):
        output["\\be"] = ("equation", "\\ee")
    return output


def inventory_text(text, source_path):
    """Return display formula environments and parser diagnostics."""
    cleaned = _strip_comments_keep_newlines(text)
    rows = []
    diagnostics = {
        "unclosed_environments": [],
        "unmatched_end_environments": [],
    }
    stack = []
    for match in BEGIN.finditer(cleaned):
        kind, environment = match.group(1), match.group(2).strip()
        if kind == "begin":
            stack.append({
                "environment": environment,
                "start": match.start(),
                "body_start": match.end(),
            })
            continue
        if not stack:
            diagnostics["unmatched_end_environments"].append({
                "environment": environment,
                "line": _line_number(cleaned, match.start()),
            })
            continue
        opener = stack.pop()
        if opener["environment"] != environment:
            diagnostics["unmatched_end_environments"].append({
                "environment": environment,
                "expected": opener["environment"],
                "line": _line_number(cleaned, match.start()),
            })
            continue
        if opener["environment"] not in OUTER_ENVIRONMENTS:
            continue
        body = cleaned[opener["body_start"]:match.start()]
        rows.append({
            "source_path": source_path,
            "source_line": _line_number(cleaned, opener["start"]),
            "end_line": _line_number(cleaned, match.start()),
            "environment": environment,
            "row_count": _count_top_level_rows(body, environment),
            "latex": (
                f"\\begin{{{environment}}}"
                f"{body.rstrip()}\n\\end{{{environment}}}"
            ),
            "labels": LABEL.findall(body),
            "tags": TAG.findall(body),
            "formal_truth": False,
            "status": "source_environment_requires_page_mapping_and_review",
        })
    for opener in reversed(stack):
        if opener["environment"] in OUTER_ENVIRONMENTS:
            diagnostics["unclosed_environments"].append({
                "environment": opener["environment"],
                "line": _line_number(cleaned, opener["start"]),
            })
    aliases = []
    known_macro_names = _known_macro_openers(cleaned)
    if "\\bea" not in known_macro_names:
        for alias_path in (
            Path(source_path).with_name("macros.tex"),
            Path(source_path).parent / "macros.tex",
        ):
            if not alias_path.is_file():
                continue
            alias_text = alias_path.read_text(encoding="utf-8-sig")
            known_macro_names.update(_known_macro_openers(alias_text))
            break
    macro_rows = _macro_environments(
        cleaned,
        known_macro_names,
        aliases,
    )
    for macro in macro_rows:
        body = cleaned[macro["body_start"]:macro["body_end"]]
        rows.append({
            "source_path": source_path,
            "source_line": _line_number(cleaned, macro["start"]),
            "end_line": _line_number(cleaned, macro["end"] - 1),
            "environment": macro["environment"],
            "row_count": _count_top_level_rows(body, macro["environment"]),
            "latex": body.rstrip(),
            "labels": LABEL.findall(body),
            "tags": TAG.findall(body),
            "environment_evidence": "macro_delimited",
            "macro_opener": macro["macro_opener"],
            "macro_closer": macro["macro_closer"],
            "formal_truth": False,
            "status": "source_environment_requires_page_mapping_and_review",
        })
    rows.sort(key=lambda row: (row["source_line"], row["environment"]))
    diagnostics["environment_counts"] = {
        environment: sum(
            row["environment"] == environment for row in rows
        )
        for environment in sorted({row["environment"] for row in rows})
    }
    diagnostics["row_count"] = sum(row["row_count"] for row in rows)
    return rows, diagnostics


def inventory_sources(sources):
    """Build a deterministic inventory from explicit in-memory sources."""
    seen_paths = set()
    output_rows = []
    output_diagnostics = {}
    for source in sources:
        path = str(source.get("path") or "")
        if not path:
            raise ValueError("source path is required")
        if path in seen_paths:
            raise ValueError(f"duplicate source path: {path}")
        seen_paths.add(path)
        rows, diagnostics = inventory_text(
            str(source.get("text") or ""),
            path,
        )
        for row in rows:
            row["document_id"] = source.get("document_id")
        output_rows.extend(rows)
        output_diagnostics[path] = diagnostics
    return {
        "schema_version": 1,
        "formal_ground_truth": False,
        "model_candidates_used": False,
        "page_mapping_complete": False,
        "source_environment_count": len(output_rows),
        "source_row_count": sum(row["row_count"] for row in output_rows),
        "diagnostics": output_diagnostics,
        "formulas": output_rows,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        sources = [
            {
                "path": str(path),
                "document_id": None,
                "text": path.read_text(encoding="utf-8-sig"),
            }
            for path in args.source
        ]
        result = inventory_sources(sources)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps({
            "source_environment_count": result["source_environment_count"],
            "source_row_count": result["source_row_count"],
            "page_mapping_complete": result["page_mapping_complete"],
        }, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
