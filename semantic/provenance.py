"""Conservatively narrow inline source crops using literal PDF text anchors.

This runs before source crop generation. It supplies horizontal localization,
not recognition confidence or proof that the candidate formula is correct.
The original parent height is retained, including stacked fractions/limits.
"""
from __future__ import annotations

from collections import Counter
from difflib import SequenceMatcher
import math
import re

import fitz

from .text_match import normalize_latex, normalize_word


def _rect(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        if not all(math.isfinite(float(v)) for v in value):
            return None
        result = fitz.Rect(value)
        return result if not result.is_empty and not result.is_infinite else None
    except (TypeError, ValueError):
        return None


def _compact(text):
    return re.sub(r'\s+', '', text)


# Recognizers may emit the other width of a punctuation mark than the source
# PDF uses. Searching the literal variant keeps anchor evidence usable instead
# of failing on a comma form.
_PUNCTUATION_VARIANTS = {'，': ',', '、': ',', '。': '.', '：': ':', '；': ';',
                         '（': '(', '）': ')', '？': '?', '！': '!'}
_CJK = re.compile(r'[\u4e00-\u9fff]')


def _literal_variants(literal):
    yield literal
    folded = ''.join(_PUNCTUATION_VARIANTS.get(character, character) for character in literal)
    if folded != literal:
        yield folded


class _AnchorPage:
    """Reuse one page's full text for textbox reads, never for clipped searches."""
    def __init__(self, page):
        self.page = page
        self.rect = page.rect
        self._text = None

    def get_textbox(self, rect):
        if self._text is None:
            self._text = self.page.get_textpage()
        return self.page.get_textbox(rect, textpage=self._text)

    def search_for(self, literal, *, clip):
        return self.page.search_for(literal, clip=clip)

    def get_text(self, mode, *, clip):
        return self.page.get_text(mode, clip=clip)

    def get_pixmap(self, **kwargs):
        return self.page.get_pixmap(**kwargs)


def _anchors(page, text, parent, before, allow_weak=False):
    """Find the longest matching literal ending/starting next to the formula.

    OCR padding is stripped. Shortening affects only the distant end of an
    anchor, never its formula-facing boundary. A matched search rectangle must
    contain the complete literal so wrapped search fragments are not evidence.
    With ``allow_weak``, punctuation-only literals are accepted when they match
    exactly once inside the parent; callers must then disambiguate several
    jobs by source order before trusting the result.
    """
    text = str(text).strip()
    if not text:
        return []
    sizes = sorted({min(len(text), n) for n in [len(text), 96, 64, 48, 32, 24, 16, 12, 8, 6, 4, 2, 1]},
                   reverse=True)
    # Weak (punctuation-only) literals are tried after every strong prefix,
    # so a strong literal earlier in the run never masks the separator that
    # actually delimits the formula.
    attempts = []
    for size in sizes:
        literal = (text[-size:] if before else text[:size]).strip()
        if not literal:
            continue
        # Very short non-CJK literals are too generic to anchor a location, but
        # one CJK character already identifies a narrow text range. In weak
        # mode a punctuation-only literal may serve as a boundary when it is
        # unique. Uniqueness inside the parent is enforced below.
        strong = sum(character.isalnum() for character in literal) >= 2 or bool(_CJK.search(literal))
        attempts.append((literal, strong))
    weak = [(text[-1:] if before else text[:1]).strip()]
    for literal, strong in attempts:
        if not strong and not allow_weak:
            continue
        matches = _anchor_variants(page, literal, parent)
        if matches:
            return matches
    if allow_weak:
        for literal in weak:
            if not literal:
                continue
            matches = _anchor_variants(page, literal, parent)
            if matches:
                return matches
    return []


def _anchor_variants(page, literal, parent):
    for variant in _literal_variants(literal):
        matches = _anchor_matches(page, variant, parent)
        if matches:
            return matches
    return []


def _anchor_matches(page, literal, parent):
    """Single-rectangle matches, plus same-line adjacent fragments that merge."""
    single = []
    seen = set()
    hits = page.search_for(literal, clip=parent)
    for rect in hits:
        # Search can return a separate rectangle for each line of a phrase.
        # Such a fragment cannot establish the original literal boundary.
        if _compact(page.get_textbox(rect)) != _compact(literal):
            continue
        key = tuple(round(value, 3) for value in rect)
        if key not in seen and parent.contains(rect):
            single.append({'text': literal, 'bbox': list(rect)})
            seen.add(key)
    if single:
        return single
    fragments = [rect for rect in hits
                 if parent.contains(rect) and _same_line_words(page, rect)]
    for rect in fragments:
        merged = _merge_adjacent(page, literal, rect, fragments, parent)
        if merged is not None:
            return [{'text': literal, 'bbox': list(merged)}]
    # Punctuation glued into a word with formula ink (the search rect spans a
    # line break, so its own text is not the literal) still has one clean
    # glyph rect inside a word frame. That rect's formula-facing edge is a
    # valid anchor boundary; the word frame itself must never become a crop.
    compact_literal = _compact(literal)
    matches = []
    seen = set()
    for word in page.get_text('words', clip=parent):
        text = _compact(str(word[4]))
        if not text or text.count(compact_literal) != 1:
            continue
        box = fitz.Rect(word[:4])
        inner = [rect for rect in page.search_for(literal, clip=box)
                 if box.contains(rect) and rect.width < .8 * box.width]
        # The glyph rect can overlap a neighbouring text line inside the word
        # frame, polluting its textbox; the word-level count check plus a
        # strictly narrower rect is the evidence, not the inner textbox.
        if len(inner) == 1:
            rect = inner[0]
            key = tuple(round(value, 3) for value in rect)
            if key not in seen:
                matches.append({'text': literal, 'bbox': list(rect), 'word_frame': True})
                seen.add(key)
    return matches


def _same_line_words(page, rect):
    return bool(page.get_text('words', clip=rect))


def _merge_adjacent(page, literal, start, fragments, parent):
    """Combine kerned/split same-line rects whose joined text equals the literal."""
    compact_literal = _compact(literal)
    ordered = sorted(fragments, key=lambda rect: (rect.y0, rect.x0))
    for index, first in enumerate(ordered):
        if first.x1 < start.x0 - .5 or first.y0 > start.y1 or first.y1 < start.y0:
            continue
        combined = fitz.Rect(first)
        text = page.get_textbox(first)
        for second in ordered[index + 1:]:
            if second.x0 < combined.x1 - .5 or second.y0 > combined.y1 or second.y1 < combined.y0:
                continue
            combined |= second
            text += page.get_textbox(second)
            if _compact(text) == compact_literal:
                if parent.contains(combined):
                    return combined
                break
            if len(_compact(text)) >= len(compact_literal):
                break
    return None


def _same_line(left, right):
    height = min(left.height, right.height)
    if height <= 0:
        return False
    overlap = max(0, min(left.y1, right.y1) - max(left.y0, right.y0))
    centers = abs((left.y0 + left.y1 - right.y0 - right.y1) / 2)
    return overlap / height >= .75 and centers <= max(2, .20 * max(left.height, right.height))


def _candidate_gaps(page, before, after, parent, allow_weak=False):
    candidates = []
    strong_left = _anchors(page, before, parent, True, False)
    strong_right = _anchors(page, after, parent, False, False)
    left_pool = strong_left if strong_left else _anchors(page, before, parent, True, True)
    right_pool = strong_right if strong_right else _anchors(page, after, parent, False, True)
    for left in left_pool:
        for right in right_pool:
            a, b = fitz.Rect(left['bbox']), fitz.Rect(right['bbox'])
            if not _same_line(a, b) or b.x0 - a.x1 < .75:
                continue
            # A paragraph can contain several visual lines. For an inline
            # formula, retaining the whole parent height leaks the next line
            # into the recognizer crop (especially when the same literal
            # appears more than once). Keep the full height for single-line
            # parents, but narrow unusually tall parents to the anchor line
            # with a small margin for superscripts and descenders.
            y0, y1 = parent.y0, parent.y1
            anchor_y = (a.y0 + a.y1 + b.y0 + b.y1) / 4
            secondary_text_line = False
            for word in page.get_text('words', clip=parent):
                word_y = (float(word[1]) + float(word[3])) / 2
                if abs(word_y - anchor_y) <= max(2, 0.35 * max(a.height, b.height)):
                    continue
                text = str(word[4])
                if re.search(r'[\u4e00-\u9fff]', text) or re.fullmatch(r'[A-Za-z]{4,}', text):
                    secondary_text_line = True
                    break
            if (parent.height > 2.2 * max(a.height, b.height)
                    and secondary_text_line):
                line_margin = max(2, 0.20 * max(a.height, b.height))
                y0 = max(parent.y0, min(a.y0, b.y0) - line_margin)
                y1 = min(parent.y1, max(a.y1, b.y1) + line_margin)
            gap = fitz.Rect(a.x1, y0, b.x0, y1)
            # An empty space between adjacent literal anchors is not a source
            # equation. Rendering also supports vector/image-only math in PDFs.
            # Exclude anchor-edge antialiasing / integer pixel rounding. Without
            # an inset, an entirely blank gap can borrow ink from its anchors.
            inset = min(1, gap.width / 4)
            ink_gap = fitz.Rect(gap.x0 + inset, gap.y0, gap.x1 - inset, gap.y1)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=ink_gap,
                                    colorspace=fitz.csGRAY, alpha=False)
            if not pixmap.samples or min(pixmap.samples) >= 240:
                continue
            # If a weak anchor literal appears again inside the claimed gap,
            # this pair almost certainly straddles a later separator: the
            # source run order places that instance between these anchors.
            # Strong-anchor gaps are exempt; long literals legitimately span
            # several separators in dense multi-formula paragraphs.
            if not strong_left or not strong_right:
                anchor_literal = _compact(left['text'])
                if anchor_literal and any(
                        rect.intersects(ink_gap) for rect in page.search_for(anchor_literal, clip=parent)
                        if not rect.intersects(a) and not rect.intersects(b)):
                    continue
            candidates.append({'bbox': list(gap), 'before': left, 'after': right,
                               'weak_pair': bool(not strong_left or not strong_right),
                               'line_y': (a.y0 + a.y1 + b.y0 + b.y1) / 4,
                               'line_height': max(a.height, b.height)})
    return candidates


def _ordered(left, right):
    tolerance = max(2, .25 * max(left['line_height'], right['line_height']))
    if abs(left['line_y'] - right['line_y']) <= tolerance:
        return left['bbox'][2] <= right['bbox'][0]
    return right['line_y'] > left['line_y'] + tolerance


def _unique_sequence(jobs):
    """Return the unique assignment, [] for impossible order, None for ambiguity."""
    solutions = []

    def visit(position, selected):
        if len(solutions) > 1:
            return
        if position == len(jobs):
            solutions.append(selected[:])
            return
        for candidate in jobs[position]['candidates']:
            if not selected or _ordered(selected[-1], candidate):
                visit(position + 1, selected + [candidate])
            if len(solutions) > 1:
                return

    visit(0, [])
    if not solutions:
        return []
    return solutions[0] if len(solutions) == 1 else None

def _containers(value, inherited_page=0):
    if isinstance(value, dict):
        page = value.get('page', inherited_page)
        if isinstance(value.get('runs'), list):
            yield value, page
        for key, child in value.items():
            if key != 'runs':
                yield from _containers(child, page)
    elif isinstance(value, list):
        for child in value:
            yield from _containers(child, inherited_page)


def _exact_formula_runs(page, parent, latex):
    """Return unique PDF word spans whose normalized text equals ``latex``."""
    desired = ''.join(normalize_latex(latex).split())
    if len(desired) < 2:
        return []
    words = []
    for raw in page.get_text('words', clip=parent):
        normalized = normalize_word(raw[4])
        box = fitz.Rect(raw[:4]) & parent
        if normalized and not box.is_empty:
            words.append((normalized, box))
    if not words:
        return []
    source = ''.join(value for value, _ in words)
    character_owners = [
        index for index, (value, _) in enumerate(words) for _ in value
    ]
    occurrences = []
    offset = 0
    while True:
        start = source.find(desired, offset)
        if start < 0:
            break
        end = start + len(desired)
        # A normalized substring inside ordinary prose (for example ``alpha``
        # inside ``alphabet``) is not evidence for an isolated formula.
        start_owner = character_owners[start] if start < len(character_owners) else None
        end_owner = character_owners[end - 1] if end else None
        starts_inside_word = start > 0 and character_owners[start - 1] == start_owner
        ends_inside_word = end < len(character_owners) and character_owners[end] == end_owner
        if starts_inside_word or ends_inside_word:
            offset = start + 1
            continue
        owners = sorted(set(character_owners[start:end]))
        if owners:
            box = fitz.Rect(words[owners[0]][1])
            for owner in owners[1:]:
                box |= words[owner][1]
            occurrences.append((start, box))
        offset = start + 1
    return occurrences


def _approximate_formula_runs(page, parent, latex):
    """Return one unambiguous long source span with small OCR glyph drift.

    Math fonts commonly expose an italic ``L`` as ``1`` to the PDF text layer.
    Exact sequence matching then loses a long formula even though the rest of
    the sequence is unique. This fallback accepts only long targets with one
    clearly best non-overlapping word range, so repeated short symbols remain
    on their parent crop for review.
    """
    desired = ''.join(normalize_latex(latex).split())
    if len(desired) < 8:
        return []
    words = []
    for raw in page.get_text('words', clip=parent):
        normalized = normalize_word(raw[4])
        box = fitz.Rect(raw[:4]) & parent
        if normalized and not box.is_empty:
            words.append((normalized, box))
    if len(words) < 2:
        return []

    candidates = []
    for start in range(len(words)):
        source = ''
        for end in range(start, len(words)):
            source += words[end][0]
            if len(source) < max(1, int(len(desired) * .75) - 2):
                continue
            if len(source) > int(len(desired) * 1.25) + 4:
                break
            ratio = SequenceMatcher(
                None, desired, source, autojunk=False
            ).ratio()
            if ratio >= .90:
                candidates.append((ratio, start, end))

    # Overlapping windows describe one occurrence. Keep the strongest window
    # per occurrence, then require the winner to be clearly better than any
    # separate occurrence elsewhere in the parent block.
    occurrences = []
    for candidate in sorted(
            candidates, key=lambda item: (-item[0], item[2] - item[1], item[1])):
        _, start, end = candidate
        if any(start <= other_end and other_start <= end
               for _, other_start, other_end in occurrences):
            continue
        occurrences.append(candidate)
    if not occurrences:
        return []
    best = occurrences[0]
    if len(occurrences) > 1 and occurrences[1][0] >= best[0] - .02:
        return []

    _, start, end = best
    box = fitz.Rect(words[start][1])
    for _, word_box in words[start + 1:end + 1]:
        box |= word_box
    return [(0, box)]


def _refine_unlocalized_inline_formulas(document, pdf, *, blocked=()):
    """Localize isolated inline blocks from an exact PDF text-layer sequence.

    Paddle can return an inline formula as its own block whose bbox spans the
    entire paragraph. There are no neighboring run anchors in that case. A
    normalized LaTeX sequence is accepted only when it occurs exactly once in
    the parent region, so repeated variables and ambiguous text retain the
    parent crop and remain reviewable.
    """
    block_regions = {}
    for block in document.get('blocks', []):
        formula_ids = set()
        if block.get('type') == 'formula' and block.get('formula_id'):
            formula_ids.add(str(block['formula_id']))
        for run in block.get('runs') or []:
            if run.get('type') == 'math' and run.get('formula_id'):
                formula_ids.add(str(run['formula_id']))
        if formula_ids and _rect(block.get('bbox')):
            for formula_id in formula_ids:
                block_regions.setdefault(formula_id, []).append(
                    _rect(block.get('bbox'))
                )

    def is_parent_region(formula, parent):
        if formula.get('crop_scope') == 'parent_block':
            return True
        containers = block_regions.get(str(formula.get('id')), [])
        if not containers:
            # Some engines return an isolated formula without any block. Only
            # the conservative area test below may treat it as croppable.
            return True
        return any(
            max(
                abs(parent[index] - container[index])
                for index in range(4)
            ) <= 1.0
            for container in containers
        )

    # Collect before committing: two fallback matches for one source occurrence
    # are equally suspect, regardless of the order of the formula list.
    proposals = []
    reserved = []
    for formula in document.get('formulas', []):
        if not formula.get('inline') or formula.get('id') in blocked:
            continue
        checks = formula.setdefault('checks', {})
        if checks.get('source_region_localized') is True:
            box = _rect(formula.get('bbox'))
            if box is not None:
                reserved.append((formula.get('page'), box))
            continue
        page_number = formula.get('page')
        parent = _rect(formula.get('bbox'))
        if (
            type(page_number) is not int
            or page_number < 0
            or page_number >= len(pdf)
            or parent is None
        ):
            continue
        parent &= pdf[page_number].rect
        if parent.is_empty:
            continue
        if not is_parent_region(formula, parent):
            reserved.append((page_number, parent))
            continue
        latex = formula.get('latex') or ''
        occurrences = _exact_formula_runs(pdf[page_number], parent, latex)
        method = 'pdf_exact_formula_text'
        if not occurrences:
            occurrences = _approximate_formula_runs(
                pdf[page_number], parent, latex
            )
            method = 'pdf_approximate_formula_text'
        if len(occurrences) != 1:
            continue
        _, found = occurrences[0]
        margin = 1.5
        found = fitz.Rect(
            max(parent.x0, found.x0 - margin),
            max(parent.y0, found.y0 - margin),
            min(parent.x1, found.x1 + margin),
            min(parent.y1, found.y1 + margin),
        )
        # This fallback repairs coarse paragraph crops. A formula that already
        # occupies much of its current box is a precise detection and must keep
        # its detector coordinates.
        if found.is_empty or found.get_area() >= parent.get_area() * .25:
            continue
        proposals.append((formula, page_number, parent, found, method))

    def same_ink(a, b):
        # Adjacent symbols can share the small crop padding, not most of a box.
        return (a & b).get_area() >= .8 * min(a.get_area(), b.get_area())

    for formula, page_number, parent, found, method in proposals:
        if any(page == page_number and same_ink(found, box) for page, box in reserved) or any(
                other is not formula and page == page_number and same_ink(found, box)
                for other, page, _, box, _ in proposals):
            _warn_region(document, formula, 'source occurrence claimed by several formulas')
            continue
        checks = formula['checks']
        formula['bbox'] = list(found)
        formula['crop_scope'] = 'formula'
        formula['source_region'] = {
            'method': method,
            'parent_bbox': list(parent),
            'page': page_number,
            'accuracy_proven': False,
        }
        checks.update(
            source_region_localized=True,
            source_region_method=method,
        )
        warning = checks.pop('source_region_warning', None)
        if warning:
            warnings = (document.get('quality') or {}).get('warnings') or []
            document.setdefault('quality', {})['warnings'] = [
                message for message in warnings if message != warning
            ]



def _warn_region(document, formula, reason):
    checks = formula.setdefault('checks', {})
    message = (f"Formula {formula.get('id', '?')}: inline source localization uncertain ({reason}); "
               'retained parent block crop for review')
    warnings = document.setdefault('quality', {}).setdefault('warnings', [])
    prior = checks.get('source_region_warning')
    if prior and prior != message and prior in warnings:
        warnings.remove(prior)
    checks.update(source_region_localized=False, source_region_method='parent_block',
                  source_region_warning=message)
    if message not in warnings:
        warnings.append(message)


def refine_inline_regions(document: dict, pdf_path) -> dict:
    """Refine parent-block inline regions in place and return the same IR.

    Text anchors must exist in the original PDF, be on the same visual line,
    and identify exactly one gap in source run order. Missing, repeated,
    different-line or inseparable consecutive-math anchors retain the full
    parent crop with an explicit warning. Existing precise regions are untouched.
    Strong literals (alnum >= 2 or any CJK) are tried first; punctuation-only
    literals may follow as weak anchors. Multi-formula paragraphs resolve only
    through the source run order: first via the unique ordered assignment, then
    by accepting single-candidate jobs in waves (each acceptance prunes later
    candidates to the run-order side of the accepted neighbor), and through a
    pin rule - an anchor instance shared with an already accepted neighbor run
    must keep its formula-facing boundary, so both formulas tile that anchor.
    A wave pass that would choose any candidate crossing the source-order
    side of an accepted neighbor is rejected outright.
    """
    formulas = {formula.get('id'): formula for formula in document.get('formulas', [])}
    pending = {fid: formula for fid, formula in formulas.items()
               if formula.get('inline') and formula.get('crop_scope') == 'parent_block'}
    if not pending:
        with fitz.open(pdf_path) as pdf:
            _refine_unlocalized_inline_formulas(document, pdf)
        return document
    containers = list(_containers(document.get('blocks', [])))
    references = Counter(run.get('formula_id') for container, _ in containers for run in container['runs']
                         if isinstance(run, dict) and run.get('type') == 'math')
    handled = set()
    blocked = set()

    def warn(formula, reason, *, structural=False):
        if structural:
            blocked.add(formula['id'])
        _warn_region(document, formula, reason)

    def accept(job, candidate):
        formula = job['formula']
        formula['bbox'] = candidate['bbox']
        formula['crop_scope'] = 'formula'
        formula['source_region'] = {'method': 'pdf_literal_text_anchors',
            'parent_bbox': job['parent_bbox'], 'before_anchor': candidate['before'],
            'after_anchor': candidate['after'], 'vertical_scope': 'parent_block',
            'accuracy_proven': False}
        checks = formula.setdefault('checks', {})
        checks.update(source_region_localized=True, source_region_method='pdf_literal_text_anchors')
        checks.pop('source_region_warning', None)

    with fitz.open(pdf_path) as pdf:
        anchor_page = None
        for container, container_page in containers:
            runs = container['runs']

            def localized_bbox(fid):
                formula = formulas.get(fid)
                if formula is None or formula.get('crop_scope') != 'formula':
                    return None
                checks = formula.get('checks') or {}
                return fitz.Rect(formula['bbox']) if checks.get('source_region_localized') else None

            def collect_jobs(allow_weak):
                nonlocal anchor_page
                jobs = []
                for position, run in enumerate(runs):
                    if not isinstance(run, dict) or run.get('type') != 'math':
                        continue
                    fid = run.get('formula_id')
                    if fid not in pending or fid in handled:
                        continue
                    formula = pending[fid]
                    handled.add(fid)
                    if references[fid] != 1:
                        warn(formula, 'formula reference is repeated in the source run stream', structural=True)
                        continue
                    parent = _rect(formula.get('bbox'))
                    try:
                        page_number = int(formula.get('page', container_page))
                        parent_page = int(container_page)
                    except (TypeError, ValueError):
                        warn(formula, 'invalid source page', structural=True)
                        continue
                    if parent is None or page_number < 0 or page_number >= len(pdf) or page_number != parent_page:
                        warn(formula, 'invalid parent bbox or inconsistent source page', structural=True)
                        continue
                    if anchor_page is None or anchor_page.page.number != page_number:
                        anchor_page = _AnchorPage(pdf[page_number])
                    page = anchor_page
                    parent = parent & page.rect
                    if parent.is_empty:
                        warn(formula, 'parent bbox is outside source page', structural=True)
                        continue
                    before_index = next((i for i in range(position - 1, -1, -1)
                                         if isinstance(runs[i], dict) and runs[i].get('type') == 'text'
                                         and str(runs[i].get('text') or '').strip()), None)
                    after_index = next((i for i in range(position + 1, len(runs))
                                        if isinstance(runs[i], dict) and runs[i].get('type') == 'text'
                                        and str(runs[i].get('text') or '').strip()), None)
                    if before_index is None or after_index is None:
                        warn(formula, 'neighboring literal text anchors are missing')
                        continue
                    if sum(isinstance(r, dict) and r.get('type') == 'math'
                           for r in runs[before_index + 1:after_index]) != 1:
                        warn(formula, 'consecutive math runs have no separating literal text anchor')
                        continue
                    left_bound = right_bound = None
                    for scan in range(position - 1, -1, -1):
                        neighbor = runs[scan]
                        if isinstance(neighbor, dict) and neighbor.get('type') == 'math':
                            bound = localized_bbox(neighbor.get('formula_id'))
                            if bound is not None:
                                left_bound = bound.x1
                                break
                    for scan in range(position + 1, len(runs)):
                        neighbor = runs[scan]
                        if isinstance(neighbor, dict) and neighbor.get('type') == 'math':
                            bound = localized_bbox(neighbor.get('formula_id'))
                            if bound is not None:
                                right_bound = bound.x0
                                break
                    candidates = _candidate_gaps(page, runs[before_index]['text'],
                                                 runs[after_index]['text'], parent, allow_weak)
                    if (left_bound is not None or right_bound is not None):
                        margin = 0.75
                        candidates = [c for c in candidates
                                      if (left_bound is None or c['bbox'][0] >= left_bound + margin)
                                      and (right_bound is None or c['bbox'][2] <= right_bound - margin)]
                    if not candidates:
                        handled.discard(fid)
                        continue
                    if len(candidates) > 64 or len(jobs) > 128:
                        warn(formula, 'too many source matches to establish trustworthy order')
                        continue
                    jobs.append({'formula': formula, 'parent_bbox': list(formula['bbox']),
                                 'candidates': candidates})
                return jobs

            resolved = []
            all_jobs = []
            for allow_weak in (False, True):
                jobs = collect_jobs(allow_weak)
                for job in jobs:
                    job['weak_attempt'] = allow_weak
                all_jobs.extend(jobs)
                # A text run anchors both of its neighboring math runs at the
                # same PDF instance. Once one neighbor is accepted, any
                # remaining candidate that crosses that shared instance to its
                # far side contradicts the source run order and is dropped
                # before the next convergence wave.
                def prune_crossings(used_anchors):
                    if not used_anchors:
                        return
                    for job in jobs:
                        if len(job['candidates']) < 2:
                            continue
                        kept = []
                        for candidate in job['candidates']:
                            crossing = False
                            for box in used_anchors:
                                for edge in ('before', 'after'):
                                    anchor = fitz.Rect(candidate[edge]['bbox'])
                                    if anchor.get_area() == 0 or not _same_line(anchor, box):
                                        continue
                                    body_x0, body_x1 = candidate['bbox'][0], candidate['bbox'][2]
                                    if anchor.intersects(box) and (body_x0 < box.x0 < body_x1 or body_x0 < box.x1 < body_x1):
                                        crossing = True
                                        break
                                if crossing:
                                    break
                            if not crossing:
                                kept.append(candidate)
                        job['candidates'] = kept

                def collect_used_anchors():
                    boxes = []
                    for job in all_jobs:
                        if job['formula'].get('crop_scope') != 'formula':
                            continue
                        for edge in ('before', 'after'):
                            anchor = job['formula'].get('source_region', {}).get(edge + '_anchor')
                            if anchor:
                                boxes.append(fitz.Rect(anchor['bbox']))
                    return boxes

                while True:
                    if not jobs:
                        break
                    sequence = _unique_sequence(jobs)
                    if sequence == []:
                        # Even singleton matches are unsafe if no complete
                        # assignment respects the order of the source runs.
                        # A unique match strictly on the correct side of every
                        # other candidate is independent of the conflicting pair.
                        for i, job in enumerate(jobs):
                            matches = job['candidates']
                            if len(matches) == 1 and all(
                                    other['candidates'] and all(
                                        _ordered(c, matches[0]) if j < i else _ordered(matches[0], c)
                                        for c in other['candidates'])
                                    for j, other in enumerate(jobs) if i != j):
                                accept(job, matches[0])
                            else:
                                blocked.add(job['formula']['id'])
                        break
                    if sequence is not None:
                        for job, candidate in zip(jobs, sequence):
                            accept(job, candidate)
                        resolved.extend(jobs)
                        break
                    forced = [job for job in jobs if len(job['candidates']) == 1]
                    if not forced:
                        break
                    for job in forced:
                        accept(job, job['candidates'][0])
                    resolved.extend(forced)
                    jobs = [job for job in jobs if len(job['candidates']) > 1]
                    prune_crossings(collect_used_anchors())
            unresolved = [job for job in all_jobs if job['formula'].get('crop_scope') != 'formula']
            for job in unresolved:
                warn(job['formula'], 'ambiguous or inconsistent source text-anchor order')
                if job['formula']['id'] not in blocked:
                    handled.discard(job['formula']['id'])

        for fid in pending.keys() - handled:
            warn(pending[fid], 'literal anchors are absent, on different lines, or enclose no source ink')
        _refine_unlocalized_inline_formulas(document, pdf, blocked=blocked)
    return document
