"""Lazy, local document adapters. No ML framework is imported at module import.

Schema references (checked against PaddleOCR 3.7.0/PaddleX 3.7.2 wheels):
https://github.com/PaddlePaddle/PaddleX/blob/develop/paddlex/inference/pipelines/paddleocr_vl/result.py
https://github.com/PaddlePaddle/PaddleOCR/blob/main/paddleocr/_pipelines/paddleocr_vl.py
https://github.com/docling-project/docling-core/tree/main/docling_core/types/doc
https://docling-project.github.io/docling/usage/enrichments/

Paddle's parsing_res_list, and Docling's reference tree, supply reading order.
Coordinates in returned IR are original PDF points with a top-left origin.
"""
from __future__ import annotations

from copy import deepcopy
import gc
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import importlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading


class EngineUnavailableError(RuntimeError):
    """An optional local engine or one of its runtime dependencies is missing."""


class EngineOutputError(ValueError):
    """Output was empty, unrecognized, or cannot preserve source provenance."""


_INFERENCE_LOCK = threading.RLock()
# Explicit math delimiters emitted by the recognizer, not textual replacement
# of placeholder tokens. Single-dollar candidates require review; unmatched or
# currency-like dollar prose remains text with a warning, never silent success.
_MATH = re.compile(r"\\\((.+?)\\\)|\\\[(.+?)\\\]|\$\$(.+?)\$\$|(?<![\\$])\$(?!\$)([ \t]*[^$\n]*?[^\s$][ \t]*)\$(?!\$)", re.S)
# Recognizers occasionally drop the closing dollar of an inline formula. If the
# remaining prose after the opening dollar starts with a LaTeX command, recover
# it as a reviewable candidate instead of leaking raw source into the document.
_UNCLOSED_DOLLAR = re.compile(r"(?<![\\$])\$(?!\$)([ \t]*(?:\\[A-Za-z]+|\\begin\{))")
_CJK_BOUNDARY = re.compile(r"[，。；：？！、（）《》“”‘’—…]|[\u4e00-\u9fff]")


def _module(name):
    try:
        return importlib.import_module(name)
    except (ImportError, OSError) as exc:
        raise EngineUnavailableError(
            f"Local engine dependency {name!r} is unavailable: {exc}. "
            "Use the configured semantic Python environment; inspect adapter_diagnostics()."
        ) from exc


def _present(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def adapter_diagnostics():
    """Package presence only: never downloads weights, imports Torch, or claims CUDA readiness."""
    result = {}
    for name, modules in {'paddle': ('paddleocr', 'paddlex', 'torch', 'transformers', 'fitz'),
                          'docling': ('docling', 'torch', 'fitz')}.items():
        missing = [m for m in modules if not _present(m)]
        versions = {}
        for dist in ('paddleocr', 'paddlex', 'torch', 'transformers') if name == 'paddle' else ('docling', 'torch'):
            try:
                versions[dist] = importlib.metadata.version(dist)
            except importlib.metadata.PackageNotFoundError:
                pass
        result[name] = {'available': not missing, 'missing': missing, 'versions': versions,
                        'runtime_verified': False, 'weights_verified': False}
    python = os.environ.get('ZHIJIAN_FORMULA_PYTHON')
    result['formula'] = {'available': bool(python and Path(python).is_file()),
                         'python': python, 'model': 'PP-FormulaNet_plus-L',
                         'runtime_verified': False,
                         'hint': 'Set ZHIJIAN_FORMULA_PYTHON to an isolated PaddleOCR/PaddlePaddle Python.'}
    return result


def _device(device):
    if device not in ('auto', 'cuda', 'cpu'):
        raise ValueError('device must be auto, cuda, or cpu')
    if device == 'cpu':
        return 'cpu'
    torch = _module('torch')
    if not torch.cuda.is_available():
        if device == 'cuda':
            raise EngineUnavailableError('CUDA was requested but this Python/Torch runtime cannot use CUDA.')
        return 'cpu'
    # Keep allocator use below the configured 7 GiB inference budget. Model
    # buffers and CUDA context may add overhead; an OOM is surfaced, not hidden.
    total = torch.cuda.get_device_properties(0).total_memory
    torch.cuda.set_per_process_memory_fraction(min(0.85, (7 * 1024**3) / total), 0)
    return 'cuda'


def _release_cuda():
    gc.collect()
    torch = sys.modules.get('torch')
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()


def _latex(text):
    text = str(text or '').strip()
    for left, right in ((r'\[', r'\]'), (r'\(', r'\)'), ('$$', '$$'), ('$', '$')):
        if text.startswith(left) and text.endswith(right) and len(text) >= len(left)+len(right):
            return text[len(left):-len(right)].strip()
    return text


class _Builder:
    def __init__(self, pdf_path, work_dir, engine):
        self.pdf_path = Path(pdf_path).resolve()
        self.work = Path(work_dir).resolve()
        self.work.mkdir(parents=True, exist_ok=True)
        self.pdf = _module('fitz').open(self.pdf_path)
        sha = hashlib.sha256(self.pdf_path.read_bytes()).hexdigest()
        self.ir = {'schema_version': 1, 'source': {'path': str(self.pdf_path), 'sha256': sha, 'pages': len(self.pdf)},
                   'blocks': [], 'formulas': [], 'quality': {'engine': engine,
                   'externally_qualified': False, 'warnings': []}}
        self.engine = engine

    def close(self):
        self.pdf.close()

    def warn(self, message):
        if message not in self.ir['quality']['warnings']:
            self.ir['quality']['warnings'].append(message)

    def identity(self, kind, page, bbox, position):
        payload = json.dumps([self.ir['source']['sha256'], page, bbox, position], ensure_ascii=True, separators=(',', ':'))
        return kind + '-' + hashlib.sha256(payload.encode()).hexdigest()[:20]

    def bbox(self, box, page):
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise EngineOutputError(f'Missing/invalid bounding box on page {page}: {box!r}')
        values = [float(x) for x in box]
        if not all(__import__('math').isfinite(v) for v in values) or values[2] <= values[0] or values[3] <= values[1]:
            raise EngineOutputError(f'Degenerate bounding box on page {page}: {box!r}')
        if page < 0 or page >= len(self.pdf):
            raise EngineOutputError(f'Page {page} outside original PDF')
        return [round(x, 4) for x in values]

    def crop(self, page, bbox, identity):
        fitz = _module('fitz')
        clip = fitz.Rect(bbox) & self.pdf[page].rect
        if clip.is_empty:
            raise EngineOutputError(f'Crop {identity} is outside page {page}')
        target = self.work / f'{identity}.png'
        self.pdf[page].get_pixmap(matrix=fitz.Matrix(2, 2), clip=clip, alpha=False).save(target)
        return str(target)

    def block(self, kind, page, bbox, position, provenance=None, **kwargs):
        bbox = self.bbox(bbox, page)
        value = {'id': self.identity('b', page, bbox, position), 'type': kind, 'page': page, 'bbox': bbox, **kwargs}
        if provenance is not None:
            value['provenance'] = provenance
        return value

    def formula(self, text, page, bbox, position, inline=False, provenance=None, crop_scope='formula'):
        bbox = self.bbox(bbox, page)
        identity = self.identity('f', page, bbox, position)
        latex = _latex(text)
        item = {'id': identity, 'page': page, 'bbox': bbox, 'inline': bool(inline),
                'crop': self.crop(page, bbox, identity), 'latex': latex,
                'candidates': [{'engine': self.engine, 'latex': latex}] if latex else [],
                'status': 'review' if latex else 'image', 'checks': {'accuracy_proven': False},
                'crop_scope': crop_scope}
        if provenance is not None:
            item['provenance'] = provenance
        self.ir['formulas'].append(item)
        return identity

    def retain_layout_metadata(self, label, text, page, bbox, provenance, *, equation_number=False):
        entry = {'label': label, 'text': text, 'page': page, 'bbox': self.bbox(bbox, page),
                 'provenance': provenance}
        key = 'equation_numbers' if equation_number else 'page_furniture'
        self.ir['source'].setdefault(key, []).append(entry)

    def associate_equation_numbers(self):
        for number in self.ir['source'].get('equation_numbers', []):
            box = number['bbox']
            candidates = []
            for formula in self.ir['formulas']:
                if formula['page'] != number['page'] or formula['inline']:
                    continue
                other = formula['bbox']
                if min(box[3], other[3]) <= max(box[1], other[1]):
                    continue
                horizontal_gap = max(0, box[0]-other[2], other[0]-box[2])
                if horizontal_gap > self.pdf[number['page']].rect.width / 3:
                    continue
                center_distance = abs((box[1]+box[3]) - (other[1]+other[3]))
                candidates.append(((horizontal_gap, center_distance), formula))
            if not candidates or not number['text'].strip():
                self.warn(f"Source equation number {number['text']!r} is unmatched; retained as metadata without inventing a formula association.")
                continue
            candidates.sort(key=lambda pair: pair[0])
            if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
                self.warn(f"Source equation number {number['text']!r} has an ambiguous formula association; retained as metadata.")
                continue
            formula = candidates[0][1]
            if 'equation_number' in formula:
                self.warn(f"Source equation number {number['text']!r} conflicts with an existing number; retained as metadata.")
                continue
            formula['equation_number'] = number['text'].strip()
            formula['equation_number_provenance'] = number['provenance']
            for block in self.ir['blocks']:
                if block.get('formula_id') == formula['id']:
                    block['equation_number'] = formula['equation_number']

    def runs(self, text, page, bbox, position, provenance=None):
        # A dropped closing dollar makes the paired-delimiter pass miss the
        # formula entirely. Recover that candidate first so the paired pass
        # sees it as a completed span instead of raw LaTeX prose.
        self._recovered_spans = []
        text = self._recover_unclosed_dollar(text)
        runs, offset = [], 0
        for i, match in enumerate(_MATH.finditer(text)):
            # Padded `$ x $` is standard raw Paddle output. A naive whitespace
            # allowance also joins two currency amounts (`$5 and $10`). Preserve
            # that numeric prose verbatim and flag it, rather than making an
            # equation out of the words between the two amounts.
            if match.group(4) is not None and re.fullmatch(r'[ \t]*[+-]?\d[\d,.]*(?:[ \t]+[A-Za-z][A-Za-z \t]*)[ \t]*', match.group(4)):
                self.warn('Ambiguous dollar currency/prose was preserved verbatim; inspect possible missing inline math.')
                continue
            if match.start() > offset:
                runs.append({'type': 'text', 'text': text[offset:match.start()]})
            inline = match.group(1) is not None or match.group(4) is not None
            fid = self.formula(next(g for g in match.groups() if g is not None), page, bbox,
                               f'{position}/math/{i}', inline, provenance, crop_scope='parent_block')
            runs.append({'type': 'math', 'formula_id': fid})
            if match.group(4) is not None:
                self.ir['formulas'][-1]['checks']['single_dollar_delimited'] = True
                self.warn('Single-dollar math is ambiguous with currency; confirm each candidate during formula review.')
            if any(start <= match.start() and match.end() <= end for start, end in self._recovered_spans):
                self.ir['formulas'][-1]['checks']['unclosed_dollar_recovered'] = True
            self.warn('Delimited math has only its parent block crop; verify its position and crop during review.')
            offset = match.end()
        if offset < len(text) or not runs:
            runs.append({'type': 'text', 'text': text[offset:]})
        if re.search(r'(?<!\\)\$', _MATH.sub('', text)):
            self.warn('Unpaired or ambiguous dollar text was preserved verbatim; inspect possible missing inline math.')
        return runs

    def _recover_unclosed_dollar(self, text):
        match = _UNCLOSED_DOLLAR.search(text)
        if not match:
            return text
        tail = text[match.end():]
        boundary = _CJK_BOUNDARY.search(tail)
        content = tail[:boundary.start()].rstrip() if boundary else tail.rstrip()
        if not content or '$' in content or '\\' not in content:
            return text
        self.warn('Unclosed single-dollar formula was recovered as a reviewable candidate; confirm it during formula review.')
        insert_at = match.end() + len(content)
        self._recovered_spans.append((match.start(), insert_at + 1))
        return text[:insert_at] + '$' + text[insert_at:]

    def finish(self):
        if not self.ir['blocks']:
            raise EngineOutputError(f'{self.engine} returned no usable blocks; conversion was not successful.')
        self.warn('Model output is unqualified; formula detection and correctness require annotated held-out evaluation.')
        return self.ir


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.cell, self.parts = [], None, None, []

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        elif tag in ('td', 'th'):
            self.cell, self.parts = {}, []
            for key, val in attrs:
                if key in ('rowspan', 'colspan'):
                    span = int(val)
                    if span < 1:
                        raise EngineOutputError('Invalid HTML table span')
                    if span > 1:
                        self.cell[key] = span
        elif tag == 'br' and self.cell is not None:
            self.parts.append('\n')

    def handle_data(self, data):
        if self.cell is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.cell['text'] = ''.join(self.parts).strip()
            if self.row is None:
                raise EngineOutputError('HTML table cell outside row')
            self.row.append(self.cell)
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def _table_rows(html):
    parser = _TableParser()
    parser.feed(html)
    parser.close()
    if not parser.rows or parser.cell is not None or parser.row is not None:
        raise EngineOutputError('Paddle table is not a recognized complete HTML table; original HTML preserved in raw output.')
    return parser.rows


def _paddle_json(result):
    data = getattr(result, 'json', result)
    if callable(data):
        data = data()
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        raise EngineOutputError('Paddle result is neither a result.json mapping nor JSON')
    return data.get('res', data)


def _retain_unread_scan(builder, page):
    """Preserve a visible raster page when recognition found no usable body."""
    source = builder.pdf[page]
    if not source.get_image_info():
        return
    fitz = _module('fitz')
    preview = source.get_pixmap(matrix=fitz.Matrix(.75, .75), colorspace=fitz.csGRAY, alpha=False)
    pixels = preview.samples
    if not pixels or min(pixels) >= 240:
        return
    bbox = list(source.rect)
    block = builder.block('figure', page, bbox, 'paddle/scan-fallback',
                          {'engine': builder.engine, 'ocr_fallback': True}, caption='')
    block['image'] = builder.crop(page, bbox, block['id'])
    builder.ir['blocks'].append(block)
    builder.warn(f'第 {page + 1} 页 OCR 未识别到正文，已保留整页图片，请核对原文。')


def normalize_paddle(results, pdf_path, work_dir):
    """Normalize documented PaddleOCRVL JSON, not its Markdown serialization."""
    builder = _Builder(pdf_path, work_dir, 'paddleocr-vl-1.6')
    seen_pages = set()
    try:
        for result in results:
            data = _paddle_json(result)
            required = ('page_index', 'width', 'height', 'parsing_res_list')
            if any(k not in data for k in required) or not isinstance(data['parsing_res_list'], list):
                raise EngineOutputError('Unknown PaddleOCRVL schema: expected page_index/width/height/parsing_res_list')
            page = data['page_index']
            if not isinstance(page, int) or page in seen_pages or not 0 <= page < len(builder.pdf):
                raise EngineOutputError(f'Invalid/duplicate Paddle page_index: {page!r}')
            seen_pages.add(page)
            width, height = float(data['width']), float(data['height'])
            if width <= 0 or height <= 0:
                raise EngineOutputError('Paddle page dimensions must be positive')
            rect = builder.pdf[page].rect
            settings = data.get('model_settings', {})
            if settings.get('use_doc_preprocessor'):
                raise EngineOutputError('Preprocessed/warped Paddle coordinates cannot be mapped to original PDF points safely.')
            start = len(builder.ir['blocks'])
            # The list order IS reading order. block_order excludes tables/images.
            for index, raw in enumerate(data['parsing_res_list']):
                if not isinstance(raw, dict) or any(k not in raw for k in ('block_label', 'block_bbox', 'block_content')):
                    raise EngineOutputError('Unknown Paddle block schema')
                bbox = raw['block_bbox']
                if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                    raise EngineOutputError('Paddle block_bbox must contain four pixel coordinates')
                bbox = [float(bbox[0])*rect.width/width, float(bbox[1])*rect.height/height,
                        float(bbox[2])*rect.width/width, float(bbox[3])*rect.height/height]
                position = f'paddle/{index}'
                provenance = {'engine': builder.engine, 'block_id': raw.get('block_id', index),
                              'block_order': raw.get('block_order'), 'pixel_bbox': raw['block_bbox'],
                              'page_pixels': [width, height], 'pdf_points': [rect.width, rect.height],
                              'group_id': raw.get('group_id')}
                label, text = raw['block_label'], raw['block_content']
                if not isinstance(text, str):
                    raise EngineOutputError(f'Paddle block_content must be a string, received {type(text).__name__}')
                if label in ('header', 'footer', 'number', 'header_image', 'footer_image'):
                    builder.retain_layout_metadata(label, text, page, bbox, provenance)
                    continue
                if label == 'formula_number':
                    builder.retain_layout_metadata(label, text, page, bbox, provenance, equation_number=True)
                    continue
                if label in ('display_formula', 'inline_formula', 'formula'):
                    fid = builder.formula(text, page, bbox, position, label == 'inline_formula', provenance)
                    if label == 'inline_formula':
                        builder.warn('Paddle emitted an isolated inline_formula block without parent spans; its engine reading-order position is retained.')
                        block = builder.block('paragraph', page, bbox, position, provenance,
                                              runs=[{'type': 'math', 'formula_id': fid}], text='')
                    else:
                        block = builder.block('formula', page, bbox, position, provenance, formula_id=fid)
                elif label == 'table':
                    rows = _table_rows(text)
                    for r, row in enumerate(rows):
                        for c, cell in enumerate(row):
                            if _MATH.search(cell['text']):
                                cell['runs'] = builder.runs(cell['text'], page, bbox, f'{position}/cell/{r}/{c}', provenance)
                    block = builder.block('table', page, bbox, position, provenance, rows=rows, html=text)
                elif label in ('image', 'chart', 'header_image', 'footer_image', 'seal'):
                    block = builder.block('figure', page, bbox, position, provenance, caption=text)
                    block['image'] = builder.crop(page, bbox, block['id'])
                else:
                    if not text.strip():
                        continue
                    headings = ('doc_title', 'paragraph_title', 'title', 'section_title')
                    known = ('text', 'content', 'abstract', 'algorithm', 'reference', 'reference_content',
                             'figure_title', 'vision_footnote', 'header', 'footer', 'footnote',
                             'aside_text', 'number', 'formula_number') + headings
                    if label not in known:
                        builder.warn(f'Unrecognized Paddle label {label!r} preserved as paragraph.')
                    block = builder.block('heading' if label in headings else 'paragraph', page, bbox, position,
                                          provenance, text=text, runs=builder.runs(text, page, bbox, position, provenance))
                    if label in headings:
                        block['level'] = 1 if label in ('doc_title', 'title') else 2
                builder.ir['blocks'].append(block)
            if len(builder.ir['blocks']) == start:
                _retain_unread_scan(builder, page)
        # Restore page order without reordering columns, tables or captions within a page.
        builder.ir['blocks'].sort(key=lambda block: block['page'])
        builder.ir['formulas'].sort(key=lambda formula: formula['page'])
        builder.associate_equation_numbers()
        if seen_pages != set(range(len(builder.pdf))):
            raise EngineOutputError(f'Paddle returned pages {sorted(seen_pages)} for a {len(builder.pdf)}-page PDF; missing pages cannot be discarded.')
        return builder.finish()
    finally:
        builder.close()


def normalize_docling(document, pdf_path, work_dir):
    """Read DoclingDocument's ordered reference tree, including InlineGroup."""
    data = document.export_to_dict() if hasattr(document, 'export_to_dict') else document
    if not isinstance(data, dict) or data.get('schema_name') != 'DoclingDocument' or not isinstance(data.get('body'), dict):
        raise EngineOutputError('Unknown DoclingDocument JSON schema')
    builder = _Builder(pdf_path, work_dir, 'docling-formula-enrichment')
    active = set()

    def resolve(ref):
        try:
            pointer = ref['$ref']
            if not pointer.startswith('#/'):
                raise KeyError(pointer)
            value = data
            for part in pointer[2:].split('/'):
                value = value[int(part)] if isinstance(value, list) else value[part]
            return value
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise EngineOutputError(f'Invalid Docling reference: {ref!r}') from exc

    def coordinates(item):
        prov = item.get('prov', [])
        if not prov:
            raise EngineOutputError(f'Docling item has no page provenance: {item.get("self_ref")}')
        p = prov[0]
        page = int(p['page_no']) - 1
        box = p['bbox']
        origin = box.get('coord_origin', 'TOPLEFT').upper()
        x1, x2 = float(box['l']), float(box['r'])
        if origin == 'BOTTOMLEFT':
            page_height = float(data['pages'][str(page+1)]['size']['height'])
            y1, y2 = page_height - float(box['t']), page_height - float(box['b'])
        elif origin == 'TOPLEFT':
            y1, y2 = float(box['t']), float(box['b'])
        else:
            raise EngineOutputError(f'Unknown Docling coordinate origin {origin}')
        size = data['pages'][str(page+1)]['size']
        actual = builder.pdf[page].rect
        bbox = [x1*actual.width/float(size['width']), y1*actual.height/float(size['height']),
                x2*actual.width/float(size['width']), y2*actual.height/float(size['height'])]
        if len(prov) > 1:
            builder.warn(f'Docling {item.get("self_ref")} has multiple provenance spans; full provenance retained, crop uses first span.')
        return page, builder.bbox(bbox, page), {'engine': builder.engine, 'self_ref': item.get('self_ref'), 'spans': prov}

    def inline_runs(item, position):
        label = item.get('label')
        children = item.get('children', [])
        has_inline_repr = item.get('text') == '' and len(children) == 1 and resolve(children[0]).get('label') == 'inline'
        if label == 'inline' or has_inline_repr:
            result = []
            for i, child in enumerate(children):
                result.extend(inline_runs(resolve(child), f'{position}/{i}'))
            return result
        page, bbox, provenance = coordinates(item)
        if label == 'formula':
            fid = builder.formula(item.get('text'), page, bbox, position, True, provenance)
            return [{'type': 'math', 'formula_id': fid}]
        result = builder.runs(item.get('text', ''), page, bbox, position, provenance)
        for i, child in enumerate(children):
            result.extend(inline_runs(resolve(child), f'{position}/{i}'))
        return result

    def bounds(item):
        if item.get('prov'):
            return coordinates(item)
        children = [bounds(resolve(c)) for c in item.get('children', [])]
        if not children or len({c[0] for c in children}) != 1:
            raise EngineOutputError('Inline Docling group lacks same-page provenance')
        boxes = [c[1] for c in children]
        return children[0][0], [min(b[0] for b in boxes), min(b[1] for b in boxes),
                                max(b[2] for b in boxes), max(b[3] for b in boxes)], {'engine': builder.engine, 'self_ref': item.get('self_ref')}

    def visit(item, position):
        identity = item.get('self_ref', position)
        if identity in active:
            raise EngineOutputError(f'Cyclic Docling reference {identity}')
        active.add(identity)
        try:
            label = item.get('label')
            has_inline_repr = False
            if label == 'inline':
                page, bbox, provenance = bounds(item)
                builder.ir['blocks'].append(builder.block('paragraph', page, bbox, position, provenance,
                                                          runs=inline_runs(item, position)))
                return
            if item.get('children') and not item.get('prov'):
                for i, child in enumerate(item['children']):
                    visit(resolve(child), f'{position}/{i}')
                return
            page, bbox, provenance = coordinates(item)
            if label == 'formula':
                fid = builder.formula(item.get('text'), page, bbox, position, False, provenance)
                block = builder.block('formula', page, bbox, position, provenance, formula_id=fid)
            elif label == 'table':
                table = item.get('data', {})
                if 'table_cells' not in table or 'num_rows' not in table:
                    raise EngineOutputError('Unknown Docling TableData schema')
                rows = [[] for _ in range(int(table['num_rows']))]
                for c, raw in enumerate(sorted(table['table_cells'], key=lambda x: (x['start_row_offset_idx'], x['start_col_offset_idx']))):
                    cell = {'text': raw.get('text', '')}
                    for src, dst in (('row_span', 'rowspan'), ('col_span', 'colspan')):
                        if raw.get(src, 1) > 1:
                            cell[dst] = raw[src]
                    if raw.get('ref'):
                        cell['runs'] = inline_runs(resolve(raw['ref']), f'{position}/cell/{c}')
                    elif _MATH.search(cell['text']):
                        cell['runs'] = builder.runs(cell['text'], page, bbox, f'{position}/cell/{c}', provenance)
                    rows[raw['start_row_offset_idx']].append(cell)
                block = builder.block('table', page, bbox, position, provenance, rows=rows)
            elif label == 'picture':
                captions = [resolve(ref).get('text', '') for ref in item.get('captions', [])]
                block = builder.block('figure', page, bbox, position, provenance, caption='\n'.join(captions))
                block['image'] = builder.crop(page, bbox, block['id'])
            elif 'text' in item:
                kind = 'heading' if label in ('title', 'section_header') else 'paragraph'
                children = item.get('children', [])
                # Match MarkdownTextSerializer.has_inline_repr in installed
                # docling_core: ordinary parent text is not a stale flattened
                # representation and must not be replaced by arbitrary children.
                has_inline_repr = item['text'] == '' and len(children) == 1 and resolve(children[0]).get('label') == 'inline'
                block = builder.block(kind, page, bbox, position, provenance, text=item['text'],
                                      runs=inline_runs(item, position) if has_inline_repr else
                                      builder.runs(item['text'], page, bbox, position, provenance))
                if kind == 'heading':
                    block['level'] = item.get('level', 1)
            else:
                raise EngineOutputError(f'Unsupported Docling item {identity}, label={label!r}')
            builder.ir['blocks'].append(block)
            if 'text' in item and not has_inline_repr:
                for i, child in enumerate(item.get('children', [])):
                    visit(resolve(child), f'{position}/{i}')
        finally:
            active.remove(identity)

    try:
        for i, ref in enumerate(data['body'].get('children', [])):
            visit(resolve(ref), f'docling/{i}')
        return builder.finish()
    finally:
        builder.close()


class PaddleAdapter:
    def parse_pdf(self, pdf_path, work_dir, device='auto', progress=None):
        paddleocr = _module('paddleocr')
        paddlex_inference = _module('paddlex.inference')
        selected = _device(device)
        work = Path(work_dir); work.mkdir(parents=True, exist_ok=True)
        if progress:
            progress('load_paddle', 0, 1)
        # Reduce both PDF and region batching; use_queues=False serializes stages.
        config = deepcopy(paddlex_inference.load_pipeline_config('PaddleOCR-VL-1.6'))
        config['batch_size'] = 1
        config['SubModules']['LayoutDetection']['batch_size'] = 1
        # PP-DocLayoutV3 postprocessing converts tensors through NumPy, which
        # does not support Torch bfloat16. Per-module overrides win over global
        # engine_config in PaddleX; keep only the large VLM in bfloat16.
        config['SubModules']['LayoutDetection'].setdefault('engine_config', {})['dtype'] = 'float32'
        config['SubModules']['VLRecognition']['batch_size'] = 1
        kwargs = {'pipeline_version': 'v1.6', 'engine': 'transformers',
                  'device': 'gpu:0' if selected == 'cuda' else 'cpu',
                  'paddlex_config': config, 'use_doc_orientation_classify': False,
                  'use_doc_unwarping': False, 'use_queues': False,
                  'format_block_content': False,
                  'engine_config': {'dtype': 'bfloat16' if selected == 'cuda' else 'float32'}}
        for env, key in (('ZHIJIAN_PADDLE_LAYOUT_DIR', 'layout_detection_model_dir'),
                         ('ZHIJIAN_PADDLE_VL_DIR', 'vl_rec_model_dir')):
            if os.environ.get(env):
                kwargs[key] = os.environ[env]
        pipeline = None
        try:
            pipeline = paddleocr.PaddleOCRVL(**kwargs)
            results = []
            for index, result in enumerate(pipeline.predict_iter(str(Path(pdf_path).resolve()))):
                data = _paddle_json(result)
                (work / f'paddle-page-{index}.json').write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
                results.append(data)
                if progress:
                    progress('parse_paddle', index+1, data.get('page_count') or index+1)
            return normalize_paddle(results, pdf_path, work)
        finally:
            if pipeline is not None:
                close = getattr(pipeline, 'close', None)
                if close:
                    close()
            del pipeline
            _release_cuda()


class DoclingAdapter:
    def parse_pdf(self, pdf_path, work_dir, device='auto', progress=None):
        converter_module = _module('docling.document_converter')
        options_module = _module('docling.datamodel.pipeline_options')
        models_module = _module('docling.datamodel.base_models')
        accelerator_module = _module('docling.datamodel.accelerator_options')
        pdf_backend_module = _module('docling.backend.pypdfium2_backend')
        selected = _device(device)
        options = options_module.PdfPipelineOptions()
        options.do_formula_enrichment = True
        options.do_table_structure = True
        options.accelerator_options = accelerator_module.AcceleratorOptions(device=selected, num_threads=4)
        # Avoid keeping page/figure rasters in GPU/RAM; source crops are rendered
        # from the original PDF after inference.
        options.generate_page_images = False
        options.generate_picture_images = False
        if progress:
            progress('parse_docling', 0, 1)
        converter = converter_module.DocumentConverter(format_options={models_module.InputFormat.PDF:
            converter_module.PdfFormatOption(pipeline_options=options,
                                            backend=pdf_backend_module.PyPdfiumDocumentBackend)})
        try:
            # PDFium supports bytes directly. This also avoids native parsers
            # opening input/resource paths through a narrow Windows encoding.
            source = Path(pdf_path).resolve()
            document_stream = models_module.DocumentStream(name=source.name, stream=BytesIO(source.read_bytes()))
            result = converter.convert(document_stream)
            status = str(getattr(getattr(result, 'status', ''), 'value', getattr(result, 'status', ''))).lower()
            if status not in ('success', ''):
                raise EngineOutputError(f'Docling conversion status={status}; partial pages cannot be silently accepted.')
            data = result.document.export_to_dict()
            work = Path(work_dir); work.mkdir(parents=True, exist_ok=True)
            (work / 'docling-document.json').write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            ir = normalize_docling(data, pdf_path, work)
            if progress:
                progress('parse_docling', 1, 1)
            return ir
        finally:
            del converter
            _release_cuda()


def get_adapter(engine='paddle'):
    if engine == 'paddle':
        return PaddleAdapter()
    if engine == 'docling':
        return DoclingAdapter()
    raise ValueError(f'Unknown semantic engine: {engine!r}')


def parse_pdf(pdf_path, work_dir, device='auto', progress=None, engine='paddle'):
    with _INFERENCE_LOCK:
        return get_adapter(engine).parse_pdf(pdf_path, Path(work_dir), device, progress)


_FORMULA_SCRIPT = r'''
import json, sys
from paddleocr import FormulaRecognition
model = FormulaRecognition(model_name="PP-FormulaNet_plus-L", device=sys.argv[2])
results = list(model.predict(input=sys.argv[1], batch_size=1))
if len(results) != 1:
    raise RuntimeError("Expected exactly one formula recognition result")
value = results[0].json
if isinstance(value, str):
    value = json.loads(value)
value = value.get("res", value)
print("ZHIJIAN_FORMULA_RESULT=" + json.dumps({"latex": value["rec_formula"]}, ensure_ascii=True))
'''


def recognize_formula(image_path, device='auto'):
    """Run PP-FormulaNet_plus-L in a separate Paddle environment, then exit.

    No constant confidence is attached. Returned text is a candidate requiring
    review; agreement with the primary model cannot establish correctness.
    """
    image = Path(image_path).resolve()
    if not image.is_file():
        raise FileNotFoundError(image)
    python = os.environ.get('ZHIJIAN_FORMULA_PYTHON')
    if not python or not Path(python).is_file():
        raise EngineUnavailableError('Set ZHIJIAN_FORMULA_PYTHON to an isolated Python with PaddleOCR and PaddlePaddle for PP-FormulaNet_plus-L.')
    if device not in ('auto', 'cuda', 'cpu'):
        raise ValueError('device must be auto, cuda, or cpu')
    # auto uses CPU here: a second process cannot share the main process GPU
    # allocator limit. CUDA is available explicitly after the first engine exits.
    selected = 'gpu:0' if device == 'cuda' else 'cpu'
    with _INFERENCE_LOCK:
        process = subprocess.run([python, '-c', _FORMULA_SCRIPT, str(image), selected],
                                 capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600)
    if process.returncode:
        raise EngineUnavailableError(f'PP-FormulaNet_plus-L failed (exit {process.returncode}): {process.stderr[-2000:]}')
    lines = [line.split('=', 1)[1] for line in process.stdout.splitlines() if line.startswith('ZHIJIAN_FORMULA_RESULT=')]
    if len(lines) != 1:
        raise EngineOutputError('Formula subprocess returned no unique structured result')
    try:
        latex = _latex(json.loads(lines[0])['latex'])
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise EngineOutputError('Malformed formula subprocess result') from exc
    if not latex:
        raise EngineOutputError('Formula recognizer returned an empty formula')
    return latex
