#!/usr/bin/env python3
"""Extract candidate-blind formula regions from font metadata in a PDF.

This utility deliberately does not read semantic IR, model output, review
status, or ground-truth files. It scans PDF text-layer font names and geometry,
clusters adjacent mathematical spans, and writes candidates that still require
human visual confirmation. The output therefore cannot claim detection truth by
itself.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
import sys

import fitz


MATH_FONT = re.compile(
    r'(?:lm)?math|msbm|msam|cmsy|cmmi|cmex|stix|symbol|pazomath',
    re.IGNORECASE,
)
MATH_STYLE_FONT = re.compile(r'italic|oblique|ital', re.IGNORECASE)
BRIDGE_CHARACTERS = frozenset("()[]{}|,.:;=+−-–*/\\^_'′″<>≤≥≈~∼")
MATH_BRIDGE_MARKERS = BRIDGE_CHARACTERS - frozenset(",:;.")
OPERATOR_NAMES = frozenset({
    'arg', 'cos', 'cov', 'det', 'dim', 'exp', 'kl', 'log', 'max', 'min',
    'sigmoid', 'sin', 'softmax', 'tan', 'tanh', 'tr', 'var',
})
DECORATIVE_TEXT = frozenset({'⃝', '©', '®'})
ASSIGNMENT_ARROWS = frozenset({'←', '→', '↔', '⇐', '⇒', '⇔', '⟵', '⟶'})
# Two-letter runs are common inside formulas (`dx`, `dz`) and are too weak to
# distinguish prose from a display expression. Sentences containing those
# formulas still provide a longer word when this check is used.
PROSE_WORD = re.compile(r'[A-Za-z]{3,}')
SHORT_PROSE_WORDS = frozenset({
    'a', 'an', 'as', 'at', 'be', 'by', 'do', 'if', 'in', 'is', 'it',
    'of', 'on', 'or', 'so', 'to', 'we',
})


def _span_text(span):
    return str(span.get('text') or '').strip()


def _span_bbox(span):
    values = span.get('bbox')
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        return None
    try:
        box = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in box):
        return None
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    return box


def is_math_span(span):
    """Return whether a text span uses a known mathematical font."""
    text = _span_text(span)
    if not text or set(text) <= DECORATIVE_TEXT:
        return False
    font = str(span.get('font') or '')
    if MATH_FONT.search(font):
        return True
    return bool(
        len(text) == 1
        and re.fullmatch(r'[A-Za-zα-ωΑ-Ωϵ]', text)
        and MATH_STYLE_FONT.search(font)
    )


def _is_bridge_span(span):
    """Allow geometry-only expansion across punctuation and short tokens."""
    text = _span_text(span)
    if not text:
        return True
    if is_math_span(span):
        return True
    if all(character in BRIDGE_CHARACTERS or character.isdigit()
           for character in text):
        return True
    font = str(span.get('font') or '')
    if len(text) == 1 and re.fullmatch(r'[A-Za-zα-ωΑ-Ωϵ]+', text):
        return True
    if text.casefold() in OPERATOR_NAMES:
        return True
    return False


def _union_bbox(spans):
    boxes = [_span_bbox(span) for span in spans]
    boxes = [box for box in boxes if box is not None]
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _dominant_baseline(spans):
    """Return the median text origin used by a span group."""
    origins = []
    for span in spans:
        origin = span.get('origin')
        if isinstance(origin, (list, tuple)) and len(origin) >= 2:
            try:
                value = float(origin[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                origins.append(value)
    if not origins:
        box = _union_bbox(spans)
        return box[3] if box is not None else None
    origins.sort()
    return origins[len(origins) // 2]


def _outside_has_prose(spans, start, end):
    for index, span in enumerate(spans):
        if start <= index <= end:
            continue
        if _contains_prose(span):
            return True
    return False


def _contains_prose(span):
    text = _span_text(span)
    if not text or is_math_span(span) or text.casefold() in OPERATOR_NAMES:
        return False
    # Prose often contains digits and mathematical punctuation, as in
    # "Equation 9." or "Figure 3(a)". Those characters do not turn the whole
    # span into mathematics. Multi-letter words identify prose spans; isolated
    # variables and parenthesized symbols do not.
    if PROSE_WORD.search(text):
        return True
    return any(
        token.casefold() in SHORT_PROSE_WORDS
        for token in re.findall(r'[A-Za-z]+', text)
    )


def _is_plain_prose_token(span):
    text = _span_text(span)
    if not text or is_math_span(span) or text.casefold() in OPERATOR_NAMES:
        return False
    # Font metadata is incomplete in many TeX PDFs: parenthesized variables
    # can be emitted with the same roman font as prose. Mathematical
    # punctuation or digits distinguish "P(X)" from a plain word such as
    # "where".
    if any(
            character in MATH_BRIDGE_MARKERS or character.isdigit()
            for character in text):
        return False
    font = str(span.get('font') or '')
    return bool(
        re.fullmatch(r'[A-Za-z]+[.,;:!?]?', text)
        and not MATH_STYLE_FONT.search(font)
    )


def _is_italic_word(span):
    text = _span_text(span)
    font = str(span.get('font') or '')
    return bool(
        len(text) >= 2
        and re.fullmatch(r'[A-Za-z]+[.,;:!?]?', text)
        and MATH_STYLE_FONT.search(font)
    )


def _is_formula_seed(spans, index):
    span = spans[index]
    if not is_math_span(span):
        return False
    text = _span_text(span)
    if len(text) != 1 or not re.fullmatch(r'[A-Za-z]', text):
        return True
    previous = next(
        (spans[pos] for pos in range(index - 1, -1, -1)
         if _span_text(spans[pos])),
        None,
    )
    following = next(
        (spans[pos] for pos in range(index + 1, len(spans))
         if _span_text(spans[pos])),
        None,
    )
    # Emphasis fonts reuse the same italic face as variables. A one-letter
    # token between two italic words is prose, as in "maximum a posteriori".
    return not (
        previous is not None
        and following is not None
        and _is_italic_word(previous)
        and _is_italic_word(following)
    )


def _can_expand(spans, current, target):
    """Stop a formula before a whitespace-delimited prose word."""
    if not _is_bridge_span(spans[target]):
        return False
    gap = (spans[target]['bbox'][0] - spans[current]['bbox'][2]
           if target > current
           else spans[current]['bbox'][0] - spans[target]['bbox'][2])
    if gap > 5:
        return False
    if not _span_text(spans[target]):
        beyond = target + 1 if target > current else target - 1
        if 0 <= beyond < len(spans) and _is_plain_prose_token(spans[beyond]):
            return False
    return True


def extract_line_regions(spans, page_index, page_height):
    """Cluster mathematical spans within one PyMuPDF text line."""
    ordered = sorted(
        [span for span in spans or [] if _span_bbox(span) is not None],
        key=lambda item: (_span_bbox(item)[0], _span_bbox(item)[1]),
    )
    seeds = [
        index for index in range(len(ordered))
        if _is_formula_seed(ordered, index)
    ]
    if not seeds:
        return []

    regions = []
    used = set()
    for seed in seeds:
        if seed in used:
            continue
        first = last = seed
        while first > 0:
            previous = ordered[first - 1]
            current = ordered[first]
            if not _can_expand(ordered, first, first - 1):
                break
            first -= 1
        while last + 1 < len(ordered):
            current = ordered[last]
            following = ordered[last + 1]
            if not _can_expand(ordered, last, last + 1):
                break
            last += 1
        used.update(range(first, last + 1))
        grouped = ordered[first:last + 1]
        text = ''.join(str(span.get('text') or '') for span in grouped).strip()
        bbox = _union_bbox(grouped)
        if (not text or set(text) <= DECORATIVE_TEXT or bbox is None
                or not any(character.isalnum() for character in text)):
            continue
        if bbox[3] < 45 or bbox[1] > page_height - 35:
            continue
        regions.append({
            'bbox': [round(value, 3) for value in bbox],
            'text': ' '.join(text.split()),
            'inline_hint': _outside_has_prose(ordered, first, last),
            'baseline': round(_dominant_baseline(grouped), 3),
            'page': page_index,
        })

    # A display formula has no prose token on its baseline. TeX adds wide
    # spacing around large operators and their limits, which can exceed the
    # small gap used to expand inline expressions. Rejoin those pieces when
    # the line is purely mathematical and the gaps remain local; a distant
    # equation number or a second column stays separate.
    if not any(_contains_prose(span) for span in ordered):
        # Parenthesized variables are not always tagged as math fonts. Once a
        # line has no plain prose token, all local non-prose spans belong to
        # its display expression. Keep a large horizontal gap as a boundary so
        # a right-aligned equation number or a second column is not consumed.
        eligible = [
            span for span in ordered
            if is_math_span(span) or not _is_plain_prose_token(span)
        ]
        display_clusters = []
        for span in eligible:
            box = _span_bbox(span)
            if box is None:
                continue
            if not display_clusters:
                display_clusters.append([span])
                continue
            previous_box = _span_bbox(display_clusters[-1][-1])
            vertical_overlap = min(previous_box[3], box[3]) - max(
                previous_box[1], box[1]
            )
            if box[0] - previous_box[2] <= 40 and vertical_overlap > 0:
                display_clusters[-1].append(span)
            else:
                display_clusters.append([span])
        display_regions = []
        for cluster in display_clusters:
            if not any(is_math_span(span) for span in cluster):
                continue
            text = ''.join(str(span.get('text') or '') for span in cluster).strip()
            bbox = _union_bbox(cluster)
            if (not text or set(text) <= DECORATIVE_TEXT or bbox is None
                    or not any(character.isalnum() for character in text)):
                continue
            display_regions.append({
                'bbox': [round(value, 3) for value in bbox],
                'text': ' '.join(text.split()),
                'inline_hint': False,
                'baseline': round(_dominant_baseline(cluster), 3),
                'page': page_index,
            })
        regions = display_regions
    return regions


def _rect_values(region):
    return [float(value) for value in region['bbox']]


def _contains_assignment_arrow(region):
    text = str(region.get('text') or '')
    return (
        ':=' in text
        or '<-' in text
        or '->' in text
        or any(character in ASSIGNMENT_ARROWS for character in text)
    )


def _continuous(left, right):
    x0, y0, x1, y1 = _rect_values(left)
    a0, b0, a1, b1 = _rect_values(right)
    y_gap = max(0.0, max(y0, b0) - min(y1, b1))
    x_gap = max(0.0, max(x0, a0) - min(x1, a1))
    overlap = min(x1, a1) - max(x0, a0)
    width = min(x1 - x0, a1 - a0)
    left_baseline = float(left.get('baseline', y1))
    right_baseline = float(right.get('baseline', b1))
    baseline_gap = abs(left_baseline - right_baseline)
    cross_baseline_inline = (
        (left.get('inline_hint') or right.get('inline_hint'))
        and (
            y_gap > 0
            or (baseline_gap > 2.0 and width >= 24.0)
        )
    )
    # Two full-height regions on vertically adjacent lines are ordinary text
    # or algorithm rows, not numerator/denominator fragments. Inline formulas
    # and assignment pseudocode can have line boxes only 2 pt apart, so
    # geometry alone otherwise chains them into one tall candidate that spans
    # the intervening prose. Display equations without assignment arrows
    # remain eligible for multi-line reconstruction.
    if (min(y1 - y0, b1 - b0) >= 10.5
            and (
                cross_baseline_inline
                or _contains_assignment_arrow(left)
                or _contains_assignment_arrow(right)
            )):
        return False
    # Superscript/subscript fragments and stacked fraction pieces nearly touch.
    # A larger vertical gap is ordinary line spacing and must not merge separate
    # formulas from adjacent lines.
    return y_gap <= 2.0 and (x_gap <= 3.0 or overlap >= width * 0.2)


def merge_regions(regions):
    """Merge vertical or superscript fragments without consuming text lines."""
    pending = []
    for region in regions:
        pending.append({
            'bbox': [round(float(value), 3) for value in region['bbox']],
            'text': str(region.get('text') or '').strip(),
            'inline_hint': bool(region.get('inline_hint')),
            'baseline': round(float(region.get(
                'baseline', region['bbox'][3]
            )), 3),
            'page': int(region.get('page', 0)),
        })

    changed = True
    while changed:
        changed = False
        merged = []
        for region in pending:
            target = next(
                (candidate for candidate in merged
                 if candidate['page'] == region['page']
                 and _continuous(candidate, region)),
                None,
            )
            if target is None:
                merged.append(region)
                continue
            boxes = [_rect_values(target), _rect_values(region)]
            target['bbox'] = [
                min(box[0] for box in boxes),
                min(box[1] for box in boxes),
                max(box[2] for box in boxes),
                max(box[3] for box in boxes),
            ]
            if region['text'] and region['text'] not in target['text']:
                target['text'] = f"{target['text']} {region['text']}".strip()
            target['inline_hint'] = (
                target['inline_hint'] and region['inline_hint']
            )
            changed = True
        pending = merged
    return pending


def extract_page_candidates(page_dict, page_index):
    """Return independent candidate regions for one PyMuPDF page dictionary."""
    page_height = float(page_dict.get('height') or 0)
    regions = []
    page_spans = []
    for block in page_dict.get('blocks', []):
        if block.get('type', 0) != 0:
            continue
        for line in block.get('lines', []):
            page_spans.extend(line.get('spans', []))
            regions.extend(
                extract_line_regions(line.get('spans', []), page_index, page_height)
            )

    # PyMuPDF can split one visual baseline into several line objects. A
    # formula-only fragment then sees no prose and is misclassified as a
    # display expression even when prose continues in a sibling line object.
    # Reinstate the inline hint from all prose spans sharing the baseline.
    prose_boxes = [
        _span_bbox(span) for span in page_spans if _contains_prose(span)
    ]
    prose_boxes = [box for box in prose_boxes if box is not None]
    for region in regions:
        if region['inline_hint']:
            continue
        box = _span_bbox(region)
        if box is None:
            continue
        region_height = box[3] - box[1]
        for prose_box in prose_boxes:
            vertical_overlap = min(box[3], prose_box[3]) - max(
                box[1], prose_box[1]
            )
            shared_height = min(region_height, prose_box[3] - prose_box[1])
            if vertical_overlap >= shared_height * .5:
                region['inline_hint'] = True
                break
    return merge_regions(regions)


def build_rows(document_id, source_sha256, pages):
    rows = []
    ordinal = 0
    for page_index, regions in enumerate(pages):
        for region in regions:
            ordinal += 1
            bbox = [round(float(value), 3) for value in region['bbox']]
            rows.append({
                'formula_id': f'{document_id}-TL{ordinal:04d}',
                'document_id': document_id,
                'source_group': document_id,
                'split': 'holdout',
                'source_sha256': source_sha256,
                'page': page_index,
                'bbox': bbox,
                'inline': bool(region.get('inline_hint')),
                'latex': '',
                'equation_number': None,
                'multi_line': bbox[3] - bbox[1] > 16,
                'complexity': None,
                'recognition_correct': None,
                'export_editable': None,
                'export_correct': None,
                'reviewed': False,
                'detection_reviewed': False,
                'bbox_provenance': 'independent_text_layer',
                'candidate_blind': True,
                'source_text': str(region.get('text') or ''),
                'notes': 'independent text-layer candidate; requires page and crop review',
            })
    return rows


def extract_document(pdf_path, document_id):
    pdf_path = Path(pdf_path).resolve()
    digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    pages = []
    with fitz.open(pdf_path) as pdf:
        for page_index, page in enumerate(pdf):
            pages.append(extract_page_candidates(
                page.get_text('dict'), page_index,
            ))
        page_count = pdf.page_count
    rows = build_rows(document_id, digest, pages)
    page_counts = defaultdict(int)
    for row in rows:
        page_counts[row['page']] += 1
    return {
        'schema_version': 1,
        'document_id': document_id,
        'source_sha256': digest,
        'page_count': page_count,
        'method': 'pdf_text_layer_math_font_clustering_v1',
        'candidate_blind': True,
        'prediction_candidates_used': False,
        'missed_formulas_included': False,
        'all_pages_reviewed': False,
        'warning': (
            'Candidates were extracted without model output but remain '
            'unreviewed; they are not detection ground truth.'
        ),
        'candidates': len(rows),
        'candidates_per_page': {
            str(page): page_counts.get(page, 0) for page in range(page_count)
        },
        'formulas': rows,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf', required=True, type=Path)
    parser.add_argument('--document-id', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--pretty', action='store_true')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if not args.pdf.is_file() or args.pdf.suffix.lower() != '.pdf':
            raise ValueError('--pdf must name an existing PDF')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.document_id):
            raise ValueError('--document-id contains unsupported characters')
        result = extract_document(args.pdf, args.document_id)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                result,
                ensure_ascii=False,
                indent=2 if args.pretty else None,
            ),
            encoding='utf-8',
        )
        print(args.output)
        return 0
    except (OSError, ValueError, RuntimeError, fitz.FileDataError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
