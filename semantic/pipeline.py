"""Semantic reconstruction orchestration; no model accuracy claims are implied."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        # Windows readers of the progress file can briefly prevent a rename.
        # Retry only that rename; never truncate a live JSON file or suppress
        # a persistent error. Other artifacts keep their fail-fast behavior.
        delays = iter((.01, .02, .04, .08, .16) if path.name.endswith('.progress.json') else ())
        while True:
            try:
                os.replace(temp, path)
                break
            except PermissionError as exc:
                delay = next(delays, None)
                if delay is None or getattr(exc, 'winerror', None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _stable_id(digest, kind, page, bbox):
    payload = f'{digest}:{kind}:{page}:' + ','.join(f'{v:.2f}' for v in bbox)
    return kind + '-' + hashlib.sha256(payload.encode()).hexdigest()[:16]


def validate_output_path(output_path, protected=()):
    output = Path(output_path).resolve()
    if output.suffix.lower() != '.docx':
        raise ValueError('Word 输出必须使用 .docx 扩展名。')
    for item in protected:
        if not item:
            continue
        source = Path(item).resolve()
        if source == output or (output.exists() and source.exists() and output.samefile(source)):
            raise ValueError('输出不能覆盖原文或语义记录。')
    return output


_FOOTNOTE_MARKER_LATEX = {
    '^{*}': '*',
    '^{{*}}': '*',
    '^{\\ast}': '*',
    '^{\\star}': '*',
    '^{\\dagger}': '†',
    '^\\dagger': '†',
    '^{\\ddagger}': '‡',
    '^\\ddagger': '‡',
}
_NUMERIC_SUPERSCRIPT_MARKER = re.compile(
    r'\^\{?([0-9]+(?:,[0-9]+)*)\}?'
)
_TABLE_TEXT_OPERATORS = {
    r'\times': '×',
    r'\cdot': '·',
    r'\div': '÷',
    r'\pm': '±',
    r'\mp': '∓',
    r'\leq': '≤',
    r'\le': '≤',
    r'\geq': '≥',
    r'\ge': '≥',
    r'\neq': '≠',
    r'\ne': '≠',
    r'\approx': '≈',
}


def _merge_text_runs(runs):
    merged = []
    for run in runs or []:
        if run.get('type') == 'text' and merged and merged[-1].get('type') == 'text':
            merged[-1] = {
                **merged[-1],
                'text': str(merged[-1].get('text') or '') + str(run.get('text') or ''),
            }
        else:
            merged.append(run)
    return merged


def demote_nonformula_fragments(document):
    """Turn table operators and footnote marks back into source text.

    OCR models commonly mark every ``$ \\times $`` span in a table as a
    formula and every author-affiliation superscript star as an equation.
    Those fragments have no mathematical content and create detection false
    positives.  Only standalone, unambiguous fragments are demoted here.
    """
    formulas = {str(formula.get('id')): formula
                for formula in document.get('formulas', [])}
    demoted = {}
    counts = {'table': 0, 'footnote': 0, 'word': 0}

    def replacement(formula, block_type, before, after):
        latex = str(formula.get('latex') or '').strip()
        compact = re.sub(r'\s+', '', latex)
        if compact in _FOOTNOTE_MARKER_LATEX:
            counts['footnote'] += 1
            return _FOOTNOTE_MARKER_LATEX[compact]
        numeric_marker = _NUMERIC_SUPERSCRIPT_MARKER.fullmatch(compact)
        if numeric_marker:
            counts['footnote'] += 1
            return numeric_marker.group(1)
        if block_type == 'table' and compact in _TABLE_TEXT_OPERATORS:
            counts['table'] += 1
            return _TABLE_TEXT_OPERATORS[compact]
        if (compact in {r'\neg', r'\lnot', r'\text{-}', '-'}
                and after[:1].islower()
                and (before[-1:].isalpha() or not after[:1].isspace())):
            counts['word'] += 1
            return ''
        return None

    def rewrite_runs(runs, block_type):
        rewritten = list(runs or [])
        for index, run in enumerate(rewritten):
            if run.get('type') != 'math':
                continue
            formula_id = str(run.get('formula_id') or '')
            formula = formulas.get(formula_id)
            if formula is None:
                continue
            before = ''.join(str(other.get('text') or '')
                             for other in rewritten[:index]
                             if other.get('type') == 'text')
            after = ''.join(str(other.get('text') or '')
                            for other in rewritten[index + 1:]
                            if other.get('type') == 'text')
            text = replacement(formula, block_type, before, after)
            if text is None:
                continue
            demoted[formula_id] = text
            rewritten[index] = {'type': 'text', 'text': text}
        return _merge_text_runs(rewritten)

    for block in document.get('blocks', []):
        block_type = block.get('type')
        if block_type == 'table':
            for row in block.get('rows') or []:
                for cell in row:
                    if cell.get('runs'):
                        cell['runs'] = rewrite_runs(cell['runs'], 'table')
        elif block.get('runs'):
            block['runs'] = rewrite_runs(block['runs'], block_type)

    if demoted:
        document['formulas'] = [
            formula for formula in document.get('formulas', [])
            if str(formula.get('id')) not in demoted
        ]
        quality = document.setdefault('quality', {})
        warnings = quality.setdefault('warnings', [])
        if counts['table']:
            warnings.append(
                f"Demoted {counts['table']} standalone table operator run(s) to text.")
        if counts['footnote']:
            warnings.append(
                f"Demoted {counts['footnote']} standalone footnote marker run(s) to text.")
        if counts['word']:
            warnings.append(
                f"Demoted {counts['word']} symbol run(s) found inside a word.")
    return document


def demote_misaligned_source_symbols(document, source_pdf):
    """Remove simple symbol detections that do not occur in their source text.

    A model can emit a one-letter formula whose bbox lands inside ordinary
    prose.  This is safe to reject only when the PDF has a text layer, the
    region is small enough to be a symbol, the region contains text, and that
    text does not contain the claimed symbol as a token.  Scanned/image-only
    formulas and broad parent-block regions remain untouched.
    """
    import fitz

    formulas = {str(formula.get('id')): formula
                for formula in document.get('formulas', [])}
    demoted = set()
    with fitz.open(source_pdf) as pdf:
        for formula_id, formula in formulas.items():
            latex = re.sub(r'\s+', '', str(formula.get('latex') or '').strip('$'))
            if not re.fullmatch(r'[A-Za-z]', latex):
                continue
            page_number = int(formula.get('page', -1))
            bbox = formula.get('bbox') or []
            if page_number < 0 or page_number >= len(pdf) or len(bbox) != 4:
                continue
            rect = fitz.Rect(bbox)
            if rect.is_empty or rect.width > 30 or rect.height > 30:
                continue
            region_text = pdf[page_number].get_textbox(rect).strip()
            if not region_text:
                continue
            if not re.search(
                    rf'(?<![A-Za-z0-9]){re.escape(latex)}(?![A-Za-z0-9])',
                    region_text):
                demoted.add(formula_id)

    if not demoted:
        return document

    def rewrite_runs(runs):
        rewritten = []
        for run in runs or []:
            if (run.get('type') == 'math'
                    and str(run.get('formula_id')) in demoted):
                rewritten.append({'type': 'text', 'text': ''})
            else:
                rewritten.append(run)
        return _merge_text_runs(rewritten)

    for block in document.get('blocks', []):
        if block.get('runs'):
            block['runs'] = rewrite_runs(block['runs'])
        for row in block.get('rows') or []:
            for cell in row:
                if cell.get('runs'):
                    cell['runs'] = rewrite_runs(cell['runs'])

    document['formulas'] = [
        formula for formula in document.get('formulas', [])
        if str(formula.get('id')) not in demoted
    ]
    warnings = document.setdefault('quality', {}).setdefault('warnings', [])
    warnings.append(
        f"Demoted {len(demoted)} simple symbol detection(s) absent from the source text.")
    return document


_MONOSPACE_FONT = re.compile(
    r'(?:consol|courier|mono|menlo|monaco|code|typewriter|console)', re.I)
_CODE_STATEMENT = re.compile(
    r'^\s*(?:'
    r'import\s+[A-Za-z_]|from\s+\S+\s+import\s+|'
    r'(?:async\s+)?def\s+[A-Za-z_]|class\s+[A-Za-z_]|'
    r'return\b|(?:if|elif|for|while|with|try|except|else|finally)\b|'
    r'@[A-Za-z_]'
    r')')
_CODE_ASSIGNMENT = re.compile(
    r'^\s*[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*\s*=')
_CODE_SECTION_TITLE = re.compile(
    r'^(?:公共引擎|问题[一二三四五六七八九十]+|验证)'
    r'[^\n]{0,48}\.py[）)](?:[：:].*)?$')


def _looks_like_source_code(text):
    """Recognize a multiline program listing without classifying prose."""
    lines = [line.strip() for line in str(text or '').splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    signals = 0
    for line in lines:
        if _CODE_STATEMENT.match(line):
            signals += 2
        elif _CODE_ASSIGNMENT.match(line):
            signals += 1
        elif line.startswith('#'):
            signals += 1
    return signals >= 2


def _looks_like_single_source_line(text):
    """Recognize a line-numbered assignment split onto a new PDF page."""
    lines = [line.strip() for line in str(text or '').splitlines() if line.strip()]
    return len(lines) == 1 and bool(_CODE_ASSIGNMENT.match(lines[0]))


def _has_monospace_source(page, bbox):
    """Check source glyphs so ordinary prose cannot trigger code reconstruction."""
    clip = __import__('fitz').Rect(bbox)
    text = page.get_text('dict', clip=clip)
    characters = 0
    monospace_characters = 0
    for block in text.get('blocks', []):
        for line in block.get('lines', []):
            for span in line.get('spans', []):
                value = str(span.get('text') or '')
                characters += len(value.strip())
                if _MONOSPACE_FONT.search(str(span.get('font') or '')):
                    monospace_characters += len(value.strip())
    return monospace_characters >= 4 and monospace_characters >= characters * .2


def _is_line_number_block(block, code):
    if block.get('page') != code.get('page') or block is code:
        return False
    lines = [line.strip() for line in str(block.get('text') or '').splitlines()
             if line.strip()]
    if len(lines) < 2 or not all(re.fullmatch(r'\d+', line) for line in lines):
        return False
    number_box = [float(value) for value in block.get('bbox') or []]
    code_box = [float(value) for value in code.get('bbox') or []]
    if len(number_box) != 4 or len(code_box) != 4:
        return False
    overlap = max(0.0, min(number_box[3], code_box[3])
                  - max(number_box[1], code_box[1]))
    height = max(.01, min(number_box[3] - number_box[1],
                         code_box[3] - code_box[1]))
    return (overlap / height >= .5
            and number_box[2] <= code_box[0] + 5
            and number_box[0] < code_box[0])


def _join_code_wrap(before, after):
    before, after = before.rstrip(), after.lstrip()
    if not before:
        return after
    if not after:
        return before
    if re.search(r'[A-Za-z0-9_]$', before) and re.match(r'[A-Za-z0-9_]', after):
        return before + ' ' + after
    return before + after


def _source_code_sections(page, bbox):
    """Rebuild logical source lines from PDF rows and a left line-number column."""
    fitz = __import__('fitz')
    box = fitz.Rect(bbox)
    # Extend only the left edge to include the adjacent line-number column.
    # Vertical expansion can clip the descenders of a preceding section title
    # into the first code line.
    search = fitz.Rect(max(0, box.x0 - 28), box.y0,
                       box.x1 + 4, box.y1)
    rows = []
    for block in page.get_text('dict', clip=search).get('blocks', []):
        for line in block.get('lines', []):
            parts = []
            for span in line.get('spans', []):
                value = str(span.get('text') or '')
                if value:
                    parts.append({'text': value, 'bbox': span.get('bbox'),
                                  'font': span.get('font') or ''})
            if parts:
                parts.sort(key=lambda part: float(part['bbox'][0]))
                rows.append({'y': (float(line['bbox'][1]) + float(line['bbox'][3])) / 2,
                             'parts': parts})
    rows.sort(key=lambda row: row['y'])
    grouped = []
    for row in rows:
        # Different glyph heights (superscripts, Chinese comments and code)
        # shift PyMuPDF line centers by up to a few points on the same row.
        if grouped and abs(grouped[-1][0] - row['y']) <= 4:
            grouped[-1][1].extend(row['parts'])
        else:
            grouped.append([row['y'], list(row['parts'])])

    sections = []
    current = {'kind': 'code', 'lines': []}

    def finish_code():
        nonlocal current
        if current and current['lines']:
            sections.append(current)
        current = None

    for _, parts in grouped:
        parts.sort(key=lambda part: float(part['bbox'][0]))
        number = None
        remainder = list(parts)
        first = parts[0]['text'].strip()
        if re.fullmatch(r'\d+', first):
            number = first
            remainder = parts[1:]
        content = ''.join(part['text'] for part in remainder).strip()
        if number is None and _CODE_SECTION_TITLE.fullmatch(content):
            finish_code()
            sections.append({'kind': 'heading', 'text': content, 'level': 2})
            current = {'kind': 'code', 'lines': []}
            continue
        if number is not None:
            if current is None:
                current = {'kind': 'code', 'lines': []}
            current['lines'].append({'number': number, 'text': content})
        elif current is not None and current['lines']:
            current['lines'][-1]['text'] = _join_code_wrap(
                current['lines'][-1]['text'], content)
        elif content:
            if current is None:
                current = {'kind': 'code', 'lines': []}
            current['lines'].append({'number': '', 'text': content})
    finish_code()
    for section in sections:
        for line in section.get('lines', []):
            value = (line['text'].replace('\u2212', '-')
                     .replace('\u00a0', ' ').rstrip())
            value = re.sub(r'(?<=\S)#(?=\s|[^\dA-Fa-f])', '  #', value)
            line['text'] = value
    return sections


def _source_code_lines(page, bbox):
    return [
        line
        for section in _source_code_sections(page, bbox)
        if section['kind'] == 'code'
        for line in section['lines']
    ]


def reconstruct_source_code_blocks(document, source_pdf):
    """Recover line-numbered, monospaced source listings before formula localization.

    PaddleOCR can return one narrow paragraph of line numbers followed by one
    large paragraph of code. It may also interpret dollar-delimited operators
    inside that code as equations. The original PDF text layer still exposes
    the monospaced glyphs and their geometry, so those page-level units can be
    safely rebuilt without guessing from OCR text alone.
    """
    import fitz

    blocks = list(document.get('blocks') or [])
    removed_blocks = set()
    replacements = {}
    demoted_formulas = set()
    reconstructed = 0
    with fitz.open(source_pdf) as pdf:
        for code in blocks:
            if code.get('type') not in ('paragraph', 'code'):
                continue
            if code.get('source_layout') == 'line-numbered':
                continue
            page_number = int(code.get('page', -1))
            bbox = code.get('bbox') or []
            source_text = str(code.get('text') or '')
            if (page_number < 0 or page_number >= len(pdf) or len(bbox) != 4
                    or not _has_monospace_source(pdf[page_number], bbox)):
                continue
            multiline = _looks_like_source_code(source_text)
            single_line = _looks_like_single_source_line(source_text)
            if not multiline and not single_line:
                continue
            sections = _source_code_sections(pdf[page_number], bbox)
            code_sections = [section for section in sections if section['kind'] == 'code']
            source_lines = sum(len(section['lines']) for section in code_sections)
            numbered_source = (
                source_lines == 1
                and code_sections[0]['lines'][0].get('number')
                if code_sections else False)
            if not code_sections or (source_lines < 2 and not numbered_source):
                continue
            for formula_id in {
                    str(run.get('formula_id'))
                    for run in code.get('runs') or []
                    if run.get('type') == 'math' and run.get('formula_id')}:
                demoted_formulas.add(formula_id)
            for other in blocks:
                if _is_line_number_block(other, code):
                    removed_blocks.add(id(other))
            replacement = []
            for section_index, section in enumerate(sections):
                if section['kind'] == 'heading':
                    replacement.append({
                        'id': f"{code.get('id', 'code')}/heading/{section_index}",
                        'type': 'heading', 'page': page_number,
                        'bbox': list(bbox), 'text': section['text'],
                        'level': section['level'],
                    })
                    continue
                lines = section['lines']
                rendered = '\n'.join(
                    f"{line['number']:>4}  {line['text']}"
                    if line['number'] else line['text']
                    for line in lines)
                value = dict(code)
                if section_index:
                    value['id'] = f"{code.get('id', 'code')}/code/{section_index}"
                value.update(type='code', text=rendered, lines=lines,
                             runs=[{'type': 'text', 'text': rendered}],
                             source_layout='line-numbered')
                replacement.append(value)
                reconstructed += 1
            replacements[id(code)] = replacement
    if not reconstructed:
        return document
    document['blocks'] = [
        replacement
        for block in blocks
        if id(block) not in removed_blocks
        for replacement in replacements.get(id(block), [block])
    ]
    if demoted_formulas:
        document['formulas'] = [
            formula for formula in document.get('formulas', [])
            if str(formula.get('id')) not in demoted_formulas
        ]
    warning = (f'Rebuilt {reconstructed} source code block(s) from monospaced PDF '
               f'lines and demoted {len(demoted_formulas)} nonformula code span(s).')
    document.setdefault('quality', {}).setdefault('warnings', []).append(warning)
    return document


def _display_crop_headroom(page, rect, wanted=8.0, minimum=2.0):
    """Choose display-crop headroom that stays with the formula's own ink.

    Integrals and radicals rise above the detector rectangle, but the OCR box
    can sit only a few points below the preceding line. Scan a strip that
    reaches into the box, find the ink band connected to the formula's own
    ink, and stop at the first clear band so the crop never includes that line.
    """
    import fitz
    max_headroom = min(wanted, rect.y0)
    if max_headroom <= minimum:
        return minimum
    matrix = fitz.Matrix(3, 3)
    into_box = 3.0
    strip = page.get_pixmap(matrix=matrix, alpha=False,
                            clip=fitz.Rect(rect.x0, rect.y0 - max_headroom,
                                           rect.x1, rect.y0 + into_box))
    samples, stride, channels = strip.samples, strip.stride, strip.n
    def row_ink(row):
        start = row * stride
        row_bytes = samples[start:start + stride]
        return min(row_bytes[i] for i in range(0, stride - (stride % channels), channels))
    dark_rows = [row for row in range(strip.height) if row_ink(row) < 200]
    if not dark_rows:
        return max_headroom
    # Row distance above the box top; rows inside the box are negative.
    dark = sorted(max_headroom - row / 3.0 for row in dark_rows)
    gap_pt = 2.0
    headroom = None
    for value in dark:
        if value > 0:
            break
        headroom = 0.0
    if headroom is None:
        return minimum
    for value in dark:
        if value <= 0:
            continue
        if value - headroom >= gap_pt:
            break
        headroom = value
    return max(minimum, headroom)


def prepare_document(document, source_pdf, assets):
    """Validate provenance and preserve source crops before accepting model output."""
    import fitz
    source_pdf, assets = Path(source_pdf).resolve(), Path(assets).resolve()
    digest = hashlib.sha256(source_pdf.read_bytes()).hexdigest()
    if not document.get('blocks'):
        raise ValueError('识别引擎没有返回文档内容，不能生成空白成功结果。')
    assets.mkdir(parents=True, exist_ok=True)
    demote_nonformula_fragments(document)
    reconstruct_source_code_blocks(document, source_pdf)
    from .provenance import _containers, refine_inline_regions
    # A wider crop cannot repair a page mismatch. Validate before emitting
    # any PNG, including for nested table cells and already precise boxes.
    formula_pages = {f['id']: f.get('page') for f in document.get('formulas', [])
                     if f.get('inline') and f.get('id')}
    for container, page in _containers(document['blocks']):
        for run in container['runs']:
            if not isinstance(run, dict) or run.get('type') != 'math':
                continue
            fid = run.get('formula_id')
            if fid in formula_pages and int(formula_pages[fid]) != int(page):
                raise ValueError('行内公式来源页与正文页不一致，已停止生成裁图。')
    document = refine_inline_regions(document, source_pdf)
    demote_misaligned_source_symbols(document, source_pdf)
    reconcile_source_list_numbers(document, source_pdf)
    associate_source_equation_numbers(document, source_pdf)
    retained_pdf = assets / 'source.pdf'
    if source_pdf != retained_pdf:
        shutil.copy2(source_pdf, retained_pdf)
    with fitz.open(source_pdf) as pdf:
        document['schema_version'] = 1
        document['source'] = {**document.get('source', {}), 'path': str(retained_pdf),
                              'original_path': str(source_pdf), 'sha256': digest, 'pages': len(pdf)}
        remap = {}
        occurrences = {}
        for formula in document.setdefault('formulas', []):
            page = int(formula.get('page', -1))
            if page < 0 or page >= len(pdf):
                raise ValueError('公式来源页超出文档范围。')
            bbox = formula.get('bbox')
            if not bbox or len(bbox) != 4:
                raise ValueError('公式缺少有效来源区域，无法核对原文。')
            rect = fitz.Rect(bbox) & pdf[page].rect
            if rect.is_empty or rect.is_infinite:
                raise ValueError('公式来源区域为空或超出页面。')
            old = formula.get('id')
            fid = _stable_id(digest, 'math', page, list(rect))
            occurrences[fid] = occurrences.get(fid, 0) + 1
            if occurrences[fid] > 1:
                # Several inline expressions may have only a parent-block crop.
                fid += '-' + str(occurrences[fid])
            if old:
                if old in remap:
                    raise ValueError('识别引擎返回重复公式编号，不能确定正文位置。')
                remap[old] = fid
            formula.update(id=fid, page=page, bbox=list(rect), reviewed=False,
                           status='review' if formula.get('latex') else 'image')
            crop = assets / (fid + '.png')
            # Keep a small source margin so glyphs touching detector edges are
            # available during human review and secondary recognition.
            if formula.get('inline'):
                crop_rect = rect + (-2, -2, 2, 2)
            else:
                headroom = _display_crop_headroom(pdf[page], rect)
                crop_rect = fitz.Rect(rect.x0 - 2, rect.y0 - headroom,
                                      rect.x1 + 2, rect.y1 + 2)
            crop_rect &= pdf[page].rect
            pdf[page].get_pixmap(matrix=fitz.Matrix(3, 3), clip=crop_rect, alpha=False).save(crop)
            formula['crop'] = str(crop)
            formula.setdefault('checks', {})
            if formula.get('inline') and rect.width < 30:
                formula['checks'].update(source_region_uncertain=True,
                                         source_region_warning='Inline formula bbox is unusually narrow; verify against parent line crop.')
                document.setdefault('quality', {}).setdefault('warnings', []).append(
                    f"Formula {fid}: narrow inline source region requires review")
            for claim in ('independently_validated', 'validation_source', 'accuracy_proven', 'human_reviewed'):
                formula['checks'].pop(claim, None)
            formula.setdefault('candidates', [])
            formula.setdefault('inline', False)
        for index, block in enumerate(document['blocks']):
            page = int(block.get('page', 0))
            if page < 0 or page >= len(pdf):
                raise ValueError('内容块来源页超出文档范围。')
            block['page'] = page
            block.setdefault('id', f'block-{index}')
            _replace_formula_refs(block, remap)
            if block.get('type') == 'figure' and not block.get('image') and block.get('bbox'):
                clip = fitz.Rect(block['bbox']) & pdf[page].rect
                if not clip.is_empty:
                    dest = assets / f'figure-{index}.png'
                    pdf[page].get_pixmap(matrix=fitz.Matrix(2, 2), clip=clip).save(dest)
                    block['image'] = str(dest)
        # Qualification is supplied only by an independent benchmark, not model JSON.
        warnings = list((document.get('quality') or {}).get('warnings') or [])
        document['source_warnings'] = list(dict.fromkeys(warnings))
        document['quality'] = {'grade': 'review', 'qualified': False, 'warnings': warnings}
    return document


def apply_text_layer_auto_acceptance(document, source_pdf):
    """Accept only formulas whose ordered symbols occur in overlapping source text."""
    import fitz
    from .quality import apply_auto_acceptance
    from .text_match import match_latex

    def overlap_fraction(word_bbox, formula_bbox):
        x0 = max(word_bbox[0], formula_bbox[0])
        y0 = max(word_bbox[1], formula_bbox[1])
        x1 = min(word_bbox[2], formula_bbox[2])
        y1 = min(word_bbox[3], formula_bbox[3])
        if x1 <= x0 or y1 <= y0:
            return 0.0
        word_area = (word_bbox[2] - word_bbox[0]) * (word_bbox[3] - word_bbox[1])
        return ((x1 - x0) * (y1 - y0) / word_area) if word_area else 0.0

    summary = {'examined': 0, 'accepted': 0, 'review': 0}
    with fitz.open(source_pdf) as pdf:
        page_words = {}
        for formula in document.get('formulas', []):
            if formula.get('reviewed') is True:
                continue
            page_index = int(formula.get('page', -1))
            bbox = [float(value) for value in formula.get('bbox') or []]
            if page_index < 0 or page_index >= len(pdf) or len(bbox) != 4:
                continue
            if page_index not in page_words:
                page_words[page_index] = list(pdf[page_index].get_text('words'))
            words = [word[4] for word in page_words[page_index]
                     if overlap_fraction(word[:4], bbox) > .35]
            verdict = apply_auto_acceptance(
                formula, match_latex(words, formula.get('latex') or ''))
            formula.update(verdict)
            summary['examined'] += 1
            if formula.get('status') == 'accepted':
                summary['accepted'] += 1
            elif formula.get('status') == 'review':
                summary['review'] += 1
    document['auto_acceptance'] = dict(summary)
    return summary


def reconcile_source_list_numbers(document, source_pdf):
    """Recover left-side list labels that formula OCR may omit or misread."""
    import fitz

    number_pattern = re.compile(r'^\s*(\d{1,3})[.)]\s*$')
    leading_number_pattern = re.compile(r'^\s*\d{1,3}[.)]\s*')
    labels = {}
    with fitz.open(source_pdf) as pdf:
        for page_index, page in enumerate(pdf):
            page_labels = []
            for block in page.get_text('dict').get('blocks', []):
                if block.get('type') != 0:
                    continue
                for line in block.get('lines', []):
                    spans = [span for span in line.get('spans', [])
                             if str(span.get('text') or '').strip()]
                    if not spans:
                        continue
                    leftmost = spans[0]
                    match = number_pattern.fullmatch(str(leftmost.get('text') or ''))
                    if match:
                        page_labels.append({
                            'text': match.group(1) + '.',
                            'bbox': [float(value) for value in leftmost['bbox']],
                        })
            labels[page_index] = (page.rect.width, page_labels)

    blocks_by_formula = {}
    for block in document.get('blocks', []):
        if block.get('type') == 'formula' and block.get('formula_id'):
            blocks_by_formula.setdefault(block['formula_id'], []).append(block)
        elif block.get('type') == 'paragraph':
            for run in block.get('runs') or []:
                if run.get('type') == 'math' and run.get('formula_id'):
                    blocks_by_formula.setdefault(run['formula_id'], []).append(block)

    for formula in document.get('formulas', []):
        page_index = int(formula.get('page', -1))
        bbox = [float(value) for value in formula.get('bbox', [])]
        if page_index not in labels or len(bbox) != 4:
            continue
        source_region = formula.get('source_region') or {}
        parent_bbox = source_region.get('parent_bbox')
        alignment_bbox = (
            [float(value) for value in parent_bbox]
            if isinstance(parent_bbox, list) and len(parent_bbox) == 4
            else bbox
        )
        page_width, page_labels = labels[page_index]
        if alignment_bbox[2] - alignment_bbox[0] < 45:
            continue
        center_y = (alignment_bbox[1] + alignment_bbox[3]) / 2
        candidates = []
        for label in page_labels:
            label_bbox = label['bbox']
            if label_bbox[0] > page_width * .2:
                continue
            vertical_delta = abs((label_bbox[1] + label_bbox[3]) / 2 - center_y)
            horizontal_delta = abs(label_bbox[0] - alignment_bbox[0])
            if vertical_delta <= 4.5 and horizontal_delta <= 8:
                candidates.append(((vertical_delta, horizontal_delta), label))
        if not candidates:
            continue
        _, label = min(candidates, key=lambda item: item[0])
        related = blocks_by_formula.get(formula.get('id'), [])
        eligible = []
        for block in related:
            if block.get('type') == 'formula':
                eligible.append(block)
                continue
            runs = block.get('runs') or []
            math_runs = [run for run in runs
                         if run.get('type') == 'math'
                         and run.get('formula_id') == formula.get('id')]
            other_text = ''.join(str(run.get('text') or '') for run in runs
                                 if run.get('type') == 'text')
            if len(math_runs) == 1 and re.fullmatch(
                    r'\s*(?:\d{1,3}[.)]\s*)?[.。,，;；:：]*\s*',
                    other_text):
                eligible.append(block)
        if not eligible:
            continue

        formula['list_number'] = label['text']
        formula['latex'] = leading_number_pattern.sub('', str(formula.get('latex') or ''), count=1)
        formula['list_number_provenance'] = {
            'source': 'pdf_text_layer', 'page': page_index, 'bbox': label['bbox']}
        formula.setdefault('checks', {})['source_list_number'] = label['text']
        for block in eligible:
            if block.get('type') == 'formula':
                block['list_number'] = label['text']
                continue
            runs = list(block.get('runs') or [])
            while runs and runs[0].get('type') == 'text':
                text = str(runs[0].get('text') or '')
                stripped = leading_number_pattern.sub('', text, count=1)
                if stripped == text:
                    break
                if stripped:
                    runs[0] = {**runs[0], 'text': stripped}
                    break
                runs.pop(0)
            runs.insert(0, {'type': 'text', 'text': label['text'] + ' '})
            block['runs'] = runs
    return document


def associate_source_equation_numbers(document, source_pdf):
    """Attach source equation labels to nearby display formulas.

    Paddle may emit a left-side label such as ``(3).`` as a separate paragraph,
    or include it in a formula crop while omitting it from the LaTeX.  The PDF
    text layer gives a reliable source when it exists.  The geometric gates
    prevent ordinary parenthesized numbers in prose from being stolen.
    """
    import fitz

    number_pattern = re.compile(r'^(?:[\(\[]\s*\d+\s*[\)\]]|（\s*\d+\s*）)\.?$')
    with fitz.open(source_pdf) as pdf:
        for page_index in range(len(pdf)):
            words = []
            for word in pdf[page_index].get_text('words'):
                text = str(word[4]).strip()
                if number_pattern.fullmatch(text):
                    words.append((tuple(float(v) for v in word[:4]), text))
            if not words:
                continue
            used = set()
            assigned = []
            formulas = [f for f in document.get('formulas', [])
                        if int(f.get('page', -1)) == page_index
                        and not f.get('inline') and not f.get('equation_number')]
            formulas.sort(key=lambda f: (float(f['bbox'][1]), float(f['bbox'][0])))
            for formula in formulas:
                bbox = [float(v) for v in formula.get('bbox', [])]
                if len(bbox) != 4:
                    continue
                best = None
                for index, (word_bbox, text) in enumerate(words):
                    if index in used:
                        continue
                    vertical_gap = max(0.0, bbox[1] - word_bbox[3], word_bbox[1] - bbox[3])
                    if vertical_gap > 6.0:
                        continue
                    if formula.get('status') == 'image':
                        # A source-crop fallback may already include a label;
                        # only attach labels wholly outside that crop.
                        outside = word_bbox[2] <= bbox[0] + .5 or word_bbox[0] >= bbox[2] - .5
                        if not outside:
                            continue
                    horizontal_gap = max(0.0, bbox[0] - word_bbox[2], word_bbox[0] - bbox[2])
                    if horizontal_gap > 30.0:
                        continue
                    center_delta = abs((word_bbox[1] + word_bbox[3]) - (bbox[1] + bbox[3]))
                    score = (vertical_gap, center_delta, horizontal_gap)
                    if best is None or score < best[0]:
                        best = (score, index, text)
                if best is None:
                    continue
                _, index, text = best
                used.add(index)
                formula['equation_number'] = text
                formula['equation_number_provenance'] = {
                    'source': 'pdf_text_layer', 'page': page_index,
                    'bbox': list(words[index][0])}
                for block in document.get('blocks', []):
                    if block.get('type') == 'formula' and block.get('formula_id') == formula['id']:
                        block['equation_number'] = text
                assigned.append((text, [float(v) for v in formula['bbox']]))
            if not assigned:
                continue
            retained = []
            for block in document.get('blocks', []):
                if block.get('page') != page_index or block.get('type') != 'paragraph':
                    retained.append(block)
                    continue
                text = str(block.get('text') or '').strip()
                bbox = [float(v) for v in block.get('bbox', [])]
                remove = False
                for number, formula_bbox in assigned:
                    if text != number or len(bbox) != 4:
                        continue
                    vertical_gap = max(0.0, formula_bbox[1] - bbox[3], bbox[1] - formula_bbox[3])
                    horizontal_gap = max(0.0, formula_bbox[0] - bbox[2], bbox[0] - formula_bbox[2])
                    if vertical_gap <= 6.0 and horizontal_gap <= 30.0:
                        remove = True
                        break
                if not remove:
                    retained.append(block)
            document['blocks'] = retained
    return document


def _replace_formula_refs(value, remap):
    if isinstance(value, dict):
        if 'formula_id' in value:
            value['formula_id'] = remap.get(value['formula_id'], value['formula_id'])
        for child in value.values():
            _replace_formula_refs(child, remap)
    elif isinstance(value, list):
        for child in value:
            _replace_formula_refs(child, remap)


def _validate_references(document):
    known = {f['id'] for f in document['formulas']}
    used = []

    def visit(value):
        if isinstance(value, dict):
            if 'formula_id' in value:
                used.append(value['formula_id'])
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(document['blocks'])
    if any(fid not in known for fid in used):
        raise ValueError('正文引用了不存在的公式。')
    unused = known - set(used)
    if unused:
        raise ValueError('识别出的公式未放回正文，拒绝静默丢失。')


def convert(source_pdf, output_path, engine='paddle', device='auto', progress=None):
    configure_runtime()
    from . import engines
    from .export import export_docx
    from .quality import summarize, validate_formula
    start = time.perf_counter()
    source_pdf, output_path = Path(source_pdf).resolve(), Path(output_path).resolve()
    validate_output_path(output_path, [source_pdf])
    if not source_pdf.is_file() or source_pdf.suffix.lower() != '.pdf':
        raise ValueError('请选择存在的 PDF 文件。')
    assets = output_path.with_suffix('.assets')
    ir_path = output_path.with_suffix('.semantic.json')
    progress_path = output_path.with_suffix('.progress.json')

    def emit(stage, done=0, total=0):
        atomic_json(progress_path, {'stage': stage, 'done': done, 'total': total,
                                   'updated_at': time.time()})
        if progress:
            progress(stage, done, total)
    emit('页面与公式识别')
    parser = getattr(engines, 'parse_pdf', None)
    if parser is None:
        parser = getattr(engines, 'parse_' + engine)
        raw = parser(str(source_pdf), assets, device=device, progress=emit)
    else:
        raw = parser(str(source_pdf), assets, device=device, progress=emit, engine=engine)
    document = prepare_document(raw, source_pdf, assets)
    _validate_references(document)
    from .secondary import compare_formulas
    if os.environ.get('ZHIJIAN_FORMULA_PYTHON'):
        emit('复杂公式交叉核对')
        compare_formulas(document, assets)
        document['source_warnings'] = list(dict.fromkeys(document['quality'].get('warnings', [])))
    else:
        if 'source_warnings' not in document or document['source_warnings'] is None:
            document['source_warnings'] = []
        document['source_warnings'].append('未配置 ZHIJIAN_FORMULA_PYTHON，复杂公式交叉识别已跳过。')
    emit('公式检查', 0, len(document['formulas']))
    for index, formula in enumerate(document['formulas']):
        result = validate_formula(formula)
        formula.update(result)
        emit('公式检查', index + 1, len(document['formulas']))
    emit('PDF 文本层自动核验')
    apply_text_layer_auto_acceptance(document, source_pdf)
    document['engine'] = engine
    atomic_json(output_path.with_suffix('.raw.semantic.json'), document)
    document['quality'] = summarize(document)
    emit('Word 排版')
    exported = export_docx(document, output_path)
    document['export'] = exported
    document['quality'] = summarize(document)
    document['quality']['export'] = {'native_formulas': int(exported.get('emitted_omml', 0))}
    atomic_json(ir_path, document)
    emit('完成，等待质量核对', len(document['blocks']), len(document['blocks']))
    return result_for_document(document, output_path, ir_path, time.perf_counter() - start)


def result_for_document(document, output_path, ir_path, seconds=0):
    quality = document.get('quality') or {}
    exported = document.get('export') or {}
    counts = quality.get('counts') or {}
    return {'ok': True, 'route': 'semantic', 'out': str(output_path),
            'secs': round(seconds, 2), 'similarity': None,
            'semantic_path': str(ir_path), 'quality': quality,
            'warns': list(dict.fromkeys(list(quality.get('warnings') or []) + list(exported.get('warnings') or []))),
            'hint': ['语义重建已生成。公式正确率尚未通过独立验收，请核对标记的公式。'],
            'audit': {'omath': int(exported.get('emitted_omml', 0)),
                      'formulas': counts.get('total', len(document.get('formulas', [])))}}


def configure_runtime():
    """Keep downloaded public assets in the project, without user-specific paths."""
    root = Path(__file__).resolve().parents[1]
    os.environ.setdefault('HF_HOME', str(root / 'models' / 'huggingface'))
    os.environ.setdefault('PADDLE_PDX_CACHE_HOME', str(root / 'models' / 'paddlex'))
    os.environ.setdefault('HF_HUB_DISABLE_SYMLINKS_WARNING', '1')
    os.environ.setdefault('PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK', 'True')
    os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')
    for name, env in [('layout', 'ZHIJIAN_PADDLE_LAYOUT_DIR'),
                      ('vision', 'ZHIJIAN_PADDLE_VL_DIR')]:
        directory = root / 'models' / name
        if (directory / 'download-manifest.json').is_file():
            os.environ.setdefault(env, str(directory))
