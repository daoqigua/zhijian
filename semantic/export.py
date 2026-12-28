"""Semantic IR to an academic DOCX with native Office equations.

Pandoc receives a JSON AST containing genuine Math nodes, never Markdown math
strings. Its native equation nodes are inserted in run order into a dynamically
styled document. The legacy OMML converter is an explicitly reported fallback.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from functools import lru_cache
from zipfile import ZipFile

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.image.exceptions import UnrecognizedImageError, UnexpectedEndOfFileError
from docx.image.image import Image
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Inches, Pt
from lxml import etree

from .columns import detect_columns
from .quality import summarize, validate_formula

ROOT = Path(__file__).resolve().parents[1]
MATH_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/math'
WORD_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
NS = {'w': WORD_NS, 'm': MATH_NS}


def _find_pandoc():
    candidates = [os.environ.get('PANDOC_PATH'), str(ROOT / '.runtime' / 'pandoc' / 'pandoc.exe'),
                  shutil.which('pandoc')]
    return next((p for p in candidates if p and Path(p).is_file()), None)


def _pandoc_latex(latex):
    """Spell the standard `\arg` operator in the form Pandoc exports natively."""
    return re.sub(r'\\arg(?![A-Za-z])', r'\\operatorname{arg}', latex)


def _font(style, size=12, east_asia='SimSun'):
    style.font.name = 'Times New Roman'
    style.font.size = Pt(size)
    fonts = style.element.get_or_add_rPr().find(qn('w:rFonts'))
    if fonts is None:
        fonts = OxmlElement('w:rFonts')
        style.element.get_or_add_rPr().append(fonts)
    for attribute, value in [('ascii', 'Times New Roman'), ('hAnsi', 'Times New Roman'),
                             ('eastAsia', east_asia), ('cs', 'Times New Roman')]:
        fonts.set(qn('w:' + attribute), value)


def _template():
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin = section.bottom_margin = Cm(2.5)
    section.left_margin = section.right_margin = Cm(2.5)
    section.header_distance = section.footer_distance = Cm(1.25)
    normal = doc.styles['Normal']
    _font(normal)
    normal.paragraph_format.line_spacing = 1.5
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.widow_control = True
    for level, size in [(1, 16), (2, 14), (3, 12), (4, 12), (5, 12), (6, 12), (7, 12), (8, 12), (9, 12)]:
        style = doc.styles[f'Heading {level}']
        _font(style, size, 'SimHei')
        style.font.bold = True
        style.font.color.rgb = normal.font.color.rgb
        style.paragraph_format.space_before = Pt(18 if level == 1 else 12)
        style.paragraph_format.space_after = Pt(8 if level <= 2 else 6)
        style.paragraph_format.keep_with_next = True
        style.paragraph_format.keep_together = True
        style.paragraph_format.line_spacing = 1.25
    for name in ['Caption', 'Normal Table']:
        _font(doc.styles[name], 10.5)
    caption = doc.styles['Caption']
    caption.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
    caption.paragraph_format.space_before = Pt(4)
    caption.paragraph_format.space_after = Pt(8)
    caption.paragraph_format.keep_together = True
    equation = doc.styles.add_style('Display Equation', WD_STYLE_TYPE.PARAGRAPH)
    equation.base_style = normal
    _font(equation)
    equation.paragraph_format.space_before = Pt(8)
    equation.paragraph_format.space_after = Pt(8)
    equation.paragraph_format.keep_together = True
    equation.paragraph_format.line_spacing = 1.5
    math_pr = doc.settings.element.find(qn('m:mathPr'))
    if math_pr is None:
        math_pr = OxmlElement('m:mathPr')
        doc.settings.element.append(math_pr)
    math_font = math_pr.find(qn('m:mathFont'))
    if math_font is None:
        math_font = OxmlElement('m:mathFont')
        math_pr.append(math_font)
    math_font.set(qn('m:val'), 'Cambria Math')
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    field = OxmlElement('w:fldSimple')
    field.set(qn('w:instr'), 'PAGE')
    footer._p.append(field)
    return doc


def _pandoc_equations(formulas, executable, reference, work):
    """Convert one batch of native Math nodes; return only verified OMML nodes."""
    selected = [f for f in formulas if validate_formula(f)['status'] != 'image']
    ast = {'pandoc-api-version': [1, 23, 1], 'meta': {}, 'blocks': []}
    for formula in selected:
        # Use inline Math here so each record maps to exactly one paragraph;
        # final placement (inline or centered display) is controlled by its IR block.
        ast['blocks'].append({'t': 'Para', 'c': [{'t': 'Math', 'c': [
            {'t': 'InlineMath'}, _pandoc_latex(validate_formula(formula)['latex'])]}]})
    ast_path, out = work / 'equations.json', work / 'equations.docx'
    ast_path.write_text(json.dumps(ast, ensure_ascii=False), encoding='utf-8')
    completed = subprocess.run([str(executable), str(ast_path), '--from=json', '--to=docx',
                                '--reference-doc=' + str(reference), '--output=' + str(out)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                               encoding='utf-8', errors='replace', check=False,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if completed.returncode or not out.exists():
        raise RuntimeError('Pandoc equation conversion failed: ' + completed.stderr[:500])
    with ZipFile(out) as archive:
        tree = etree.fromstring(archive.read('word/document.xml'))
    paragraphs = tree.xpath('/w:document/w:body/w:p', namespaces=NS)
    if len(paragraphs) != len(selected):
        raise RuntimeError('Pandoc equation paragraph count does not match formula records')
    result, warnings, failed = {}, [], []
    for formula, paragraph in zip(selected, paragraphs):
        nodes = paragraph.xpath('.//m:oMath', namespaces=NS)
        leaked = ''.join(paragraph.xpath('.//w:t/text()', namespaces=NS)).strip()
        if nodes and not leaked:
            result[formula['id']] = [copy.deepcopy(n) for n in nodes]
        else:
            failed.append(formula)
    if failed:
        # An unsupported TeX construct in one formula is not a reason to lose
        # its editable content when the complete existing fallback supports it.
        fallback = _legacy_equations(failed)
        for formula in failed:
            fid = formula['id']
            if fid in fallback:
                result[fid] = fallback[fid]
                warnings.append(f'Formula {fid}: Pandoc unsupported math exported with existing OMML fallback; review source crop')
            else:
                warnings.append(f'Formula {fid}: Pandoc and complete OMML fallback failed; source crop retained')
    if completed.stderr.strip():
        warnings.append('Pandoc: ' + completed.stderr.strip()[:1200])
    return result, warnings


def _legacy_equations(formulas):
    path = ROOT / 'scripts' / 'latex_omml.py'
    spec = importlib.util.spec_from_file_location('_semantic_legacy_omml', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    nodes = {}
    for formula in formulas:
        if validate_formula(formula)['status'] == 'image':
            continue
        # The legacy batch helper skips failed rows. Convert each source row
        # explicitly so a partial expression can never replace the whole crop.
        rows = module.split_rows(module.sanitize(validate_formula(formula)['latex']))
        converted = [module.latex_to_omml(row, trusted=True) for row in rows]
        if not converted or any(node is None for node in converted):
            continue
        if len(converted) == 1:
            nodes[formula['id']] = converted
            continue
        # One native equation array preserves line boundaries and keeps the
        # entire source equation (and its source number) as a single object.
        nodes[formula['id']] = [_equation_array(converted)]
    return nodes


def _equation_array(converted):
    equation = OxmlElement('m:oMath')
    array = OxmlElement('m:eqArr')
    properties = OxmlElement('m:eqArrPr')
    justification = OxmlElement('m:baseJc')
    justification.set(qn('m:val'), 'center')
    properties.append(justification)
    array.append(properties)
    for row in converted:
        expression = OxmlElement('m:e')
        for child in row:
            expression.append(copy.deepcopy(child))
        array.append(expression)
    equation.append(array)
    return equation


@lru_cache(maxsize=1)
def _measurement_font():
    try:
        import fitz
        path = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts' / 'cambria.ttc'
        return fitz.Font(fontfile=str(path)) if path.is_file() else fitz.Font('tiro')
    except (ImportError, OSError, RuntimeError):
        return None


def _native_width(node, size=12):
    """Conservative width estimate in points; retain a separate layout margin.

    Font metrics and native structure avoid treating LaTeX command length as
    visual width. This remains a layout estimate, not a renderer validation.
    """
    name = etree.QName(node).localname
    if name.endswith('Pr') or name in {'rFonts', 'sz', 'sty', 'ctrlPr'}:
        return 0
    if name == 'r':
        text = ''.join(node.itertext())
        font = _measurement_font()
        width = font.text_length(text, fontsize=size) if font else len(text) * size * .6
        return width + sum(text.count(operator) for operator in '+-=<>') * size * .15
    children = {etree.QName(child).localname: child for child in node}
    part = lambda key, scale=1: _native_width(children[key], size * scale) if key in children else 0
    if name == 'f':
        return max(part('num', .9), part('den', .9)) + size * .35
    if name in {'sSub', 'sSup', 'sSubSup'}:
        return part('e') + max(part('sub', .7), part('sup', .7))
    if name in {'limLow', 'limUpp'}:
        return max(part('e'), part('lim', .7))
    if name == 'rad':
        return part('e') + size * .8 + part('deg', .5)
    if name == 'nary':
        return part('e') + max(size, part('sub', .7), part('sup', .7)) + size * .3
    if name == 'd':
        return sum(_native_width(child, size) for child in node) + size
    if name == 'eqArr':
        return max((_native_width(child, size) for child in node if etree.QName(child).localname == 'e'), default=0)
    if name == 'm':
        rows = [[_native_width(cell, size) for cell in row if etree.QName(cell).localname == 'e']
                for row in node if etree.QName(row).localname == 'mr']
        columns = max((len(row) for row in rows), default=0)
        return sum(max((row[i] for row in rows if i < len(row)), default=0) for i in range(columns)) + max(0, columns - 1) * size
    return sum(_native_width(child, size) for child in node)


@lru_cache(maxsize=512)
def _mathtext_width(latex):
    try:
        from matplotlib.mathtext import MathTextParser
        from matplotlib.font_manager import FontProperties
        return float(MathTextParser('path').parse('$' + latex + '$', dpi=72, prop=FontProperties(size=12)).width)
    except (ImportError, ValueError, RuntimeError):
        return 0


def _formula_width(latex, converted):
    return max(_mathtext_width(latex), max((_native_width(node) for node in converted), default=0))


def _safe_display_pieces(latex):
    """Split only before top-level binary/relation tokens, preserving all bytes."""
    boundaries, braces, parentheses, brackets, delimiters, environments = [], 0, 0, 0, 0, 0
    relation_commands = {'sim', 'approx', 'simeq', 'equiv', 'le', 'leq', 'ge', 'geq', 'ne', 'neq', 'pm', 'mp', 'to'}
    position = 0
    while position < len(latex):
        character = latex[position]
        command = re.match(r'\\([A-Za-z]+|.)', latex[position:]) if character == '\\' else None
        token = command.group(0) if command else character
        name = command.group(1) if command else None
        top = braces == parentheses == brackets == delimiters == environments == 0
        previous = latex[:position].rstrip()[-1:] if position else ''
        if top and (token in {'+', '-', '=', '<', '>'} or name in relation_commands):
            if previous and previous not in '+-=<>*/(^_,':
                boundaries.append(position)
        if command:
            if name in {'left', 'bigl', 'Bigl', 'biggl', 'Biggl'}:
                delimiters += 1
            elif name in {'right', 'bigr', 'Bigr', 'biggr', 'Biggr'}:
                delimiters -= 1
            elif name == 'begin':
                environments += 1
            elif name == 'end':
                environments -= 1
        else:
            if character == '{':
                braces += 1
            elif character == '}':
                braces -= 1
            elif character == '(':
                parentheses += 1
            elif character == '[':
                brackets += 1
            elif character == ')':
                # Intervals may intentionally mix bracket styles, as in [0,1).
                if parentheses:
                    parentheses -= 1
                elif brackets:
                    brackets -= 1
                else:
                    return [latex]
            elif character == ']':
                if brackets:
                    brackets -= 1
                elif parentheses:
                    parentheses -= 1
                else:
                    return [latex]
        position += len(token)
    if any(value != 0 for value in [braces, parentheses, brackets, delimiters, environments]):
        return [latex]
    indices = [0] + boundaries + [len(latex)]
    return [latex[start:end] for start, end in zip(indices, indices[1:]) if start < end]


def _fit_display_equations(formulas, nodes, executable, reference, work, content_width):
    layouts, warnings = {}, []
    for formula in formulas:
        fid = formula['id']
        if formula.get('inline') or fid not in nodes:
            continue
        latex = validate_formula(formula)['latex']
        width = _formula_width(latex, nodes[fid])
        # A margin covers math-font metric differences, relation spacing and
        # source equation numbers; it does not reduce the 12 pt equation font.
        native_rows = max((len(node.xpath('.//m:eqArr/m:e', namespaces=NS)) for node in nodes[fid]), default=0)
        fit_ratio = .94 if native_rows > 1 else .86
        if width <= content_width * fit_ratio:
            continue
        pieces = _safe_display_pieces(latex)
        rows, current, success = [], '', len(pieces) > 1
        for piece in pieces:
            joined = current + piece
            measured = _legacy_equations([{'id': 'measure', 'latex': joined}]).get('measure', [])
            joined_width = _formula_width(joined, measured)
            if current and joined_width > content_width * .80:
                rows.append(current)
                current = piece
            else:
                current = joined
            measured = _legacy_equations([{'id': 'measure', 'latex': current}]).get('measure', [])
            if _formula_width(current, measured) > content_width * .80:
                success = False
                break
        if current:
            rows.append(current)
        success = success and len(rows) > 1 and ''.join(rows) == latex
        converted = []
        if success:
            row_formulas = [{'id': f'{fid}/layout/{i}', 'latex': row} for i, row in enumerate(rows)]
            try:
                if executable:
                    result, messages = _pandoc_equations(row_formulas, executable, reference, work)
                    warnings.extend(messages)
                else:
                    result = _legacy_equations(row_formulas)
                for row in row_formulas:
                    group = result.get(row['id'], [])
                    if len(group) != 1:
                        success = False
                        break
                    converted.append(group[0])
            except (OSError, RuntimeError, subprocess.SubprocessError, etree.XMLSyntaxError):
                success = False
        if success:
            nodes[fid] = [_equation_array(converted)]
            layouts[fid] = {'method': 'safe_top_level_breaks', 'rows': rows,
                            'estimated_original_width_pt': width, 'content_width_pt': content_width}
            warnings.append(f'Formula {fid}: long display wrapped into {len(rows)} native rows to fit page width')
        else:
            nodes.pop(fid, None)
            layouts[fid] = {'method': 'source_crop', 'reason': 'long display has no complete safe width-preserving split'}
            warnings.append(f'Formula {fid}: long display exceeds safe page width; complete source crop retained')
    return layouts, warnings


def _image(paragraph, path, bbox=None, inline=False, max_width=6.299):
    if not path or not Path(path).is_file():
        return False
    try:
        # Physical dimensions come from the PDF source rectangle when available.
        # python-docx supplies aspect ratio from image metadata for the other axis.
        image = Image.from_file(str(path))
        width = max(1, float(bbox[2]) - float(bbox[0])) / 72 if bbox and len(bbox) == 4 else None
        if width is None:
            width = min(image.width / 914400, 6.299)
        width = min(width, max_width)
        height = width * image.px_height / image.px_width
        maximum_height = .30 if inline else 9.0
        if height > maximum_height:
            width *= maximum_height / height
        paragraph.add_run().add_picture(str(path), width=Inches(width))
        return True
    except (OSError, ValueError, KeyError, TypeError, UnrecognizedImageError, UnexpectedEndOfFileError):
        return False


def _math_font(nodes):
    for node in nodes:
        for run in node.iter(qn('m:r')):
            properties = run.find(qn('w:rPr'))
            if properties is None:
                properties = OxmlElement('w:rPr')
                math_properties = run.find(qn('m:rPr'))
                run.insert(run.index(math_properties) + 1 if math_properties is not None else 0, properties)
            fonts = properties.find(qn('w:rFonts'))
            if fonts is None:
                fonts = OxmlElement('w:rFonts')
                properties.append(fonts)
            for key in ['ascii', 'hAnsi', 'eastAsia']:
                fonts.set(qn('w:' + key), 'Cambria Math')


def _compact_cell_margins(cell, twips=28):
    properties = cell._tc.get_or_add_tcPr()
    margins = properties.find(qn('w:tcMar'))
    if margins is None:
        margins = OxmlElement('w:tcMar')
        properties.append(margins)
    for side in ('top', 'left', 'bottom', 'right'):
        element = margins.find(qn('w:' + side))
        if element is None:
            element = OxmlElement('w:' + side)
            margins.append(element)
        element.set(qn('w:w'), str(twips))
        element.set(qn('w:type'), 'dxa')


def _shade_cell(cell, fill):
    properties = cell._tc.get_or_add_tcPr()
    shading = properties.find(qn('w:shd'))
    if shading is None:
        shading = OxmlElement('w:shd')
        properties.append(shading)
    shading.set(qn('w:fill'), fill)


def _code_borders(table):
    properties = table._tbl.tblPr
    borders = properties.find(qn('w:tblBorders'))
    if borders is None:
        borders = OxmlElement('w:tblBorders')
        properties.append(borders)
    for side in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        edge = borders.find(qn('w:' + side))
        if edge is None:
            edge = OxmlElement('w:' + side)
            borders.append(edge)
        edge.set(qn('w:val'), 'single')
        edge.set(qn('w:sz'), '4')
        edge.set(qn('w:space'), '0')
        edge.set(qn('w:color'), 'D8DEE9')


def _insert_in_order(parent, child, successors):
    for existing in parent:
        if existing.tag in successors:
            existing.addprevious(child)
            return
    parent.append(child)


def _academic_three_line_borders(table):
    """Apply academic three-line borders without changing code-block tables."""
    properties = table._tbl.tblPr
    for old in properties.findall(qn('w:tblBorders')):
        properties.remove(old)
    borders = OxmlElement('w:tblBorders')
    for edge, value, size in (
        ('top', 'single', '12'),
        ('left', 'none', '0'),
        ('bottom', 'single', '12'),
        ('right', 'none', '0'),
        ('insideH', 'none', '0'),
        ('insideV', 'none', '0'),
    ):
        element = OxmlElement('w:' + edge)
        element.set(qn('w:val'), value)
        if value != 'none':
            element.set(qn('w:sz'), size)
            element.set(qn('w:space'), '0')
            element.set(qn('w:color'), '000000')
        borders.append(element)
    _insert_in_order(properties, borders, {
        qn('w:shd'), qn('w:tblLayout'), qn('w:tblCellMar'), qn('w:tblLook'),
        qn('w:tblCaption'), qn('w:tblDescription'), qn('w:tblPrChange'),
    })
    width = properties.find(qn('w:tblW'))
    if width is None:
        width = OxmlElement('w:tblW')
        _insert_in_order(properties, width, {
            qn('w:jc'), qn('w:tblCellSpacing'), qn('w:tblInd'),
            qn('w:tblBorders'), qn('w:shd'), qn('w:tblLayout'),
        })
    width.set(qn('w:type'), 'pct')
    width.set(qn('w:w'), '5000')

    seen = set()
    for cell in table.rows[0].cells:
        if id(cell._tc) in seen:
            continue
        seen.add(id(cell._tc))
        cell_properties = cell._tc.get_or_add_tcPr()
        for old in cell_properties.findall(qn('w:tcBorders')):
            cell_properties.remove(old)
        cell_borders = OxmlElement('w:tcBorders')
        bottom = OxmlElement('w:bottom')
        bottom.set(qn('w:val'), 'single')
        bottom.set(qn('w:sz'), '6')
        bottom.set(qn('w:space'), '0')
        bottom.set(qn('w:color'), '000000')
        cell_borders.append(bottom)
        _insert_in_order(cell_properties, cell_borders, {
            qn('w:shd'), qn('w:noWrap'), qn('w:tcMar'),
            qn('w:textDirection'), qn('w:tcFitText'), qn('w:vAlign'),
            qn('w:hideMark'), qn('w:headers'), qn('w:cellIns'),
            qn('w:cellDel'), qn('w:cellMerge'), qn('w:tcPrChange'),
        })


def export_docx(document: dict, output_path: str | Path) -> dict:
    """Export all IR blocks in order, reporting actual native/image occurrences."""
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    formulas = document.get('formulas', [])
    ids = [f.get('id') for f in formulas]
    if None in ids or len(ids) != len(set(ids)):
        raise ValueError('Every formula must have a unique stable id')
    lookup = {f['id']: f for f in formulas}
    warnings = list(summarize(document)['warnings'])
    doc = _template()
    blocks = document.get('blocks', [])
    plan = detect_columns(blocks)
    if plan:
        plan.configure(doc)
    executable = _find_pandoc()
    engine = 'pandoc' if executable else 'legacy-omml'
    nodes = {}
    with tempfile.TemporaryDirectory(prefix='semantic-export-') as temp:
        work = Path(temp)
        reference = work / 'reference.docx'
        doc.save(reference)
        if executable:
            try:
                nodes, pandoc_warnings = _pandoc_equations(formulas, executable, reference, work)
                warnings.extend(pandoc_warnings)
            except (OSError, RuntimeError, subprocess.SubprocessError, etree.XMLSyntaxError) as exc:
                warnings.append(str(exc))
                engine = 'legacy-omml'
        if engine == 'legacy-omml':
            warnings.append('Pandoc unavailable or failed; using existing OMML fallback with limited LaTeX coverage')
            try:
                nodes = _legacy_equations(formulas)
            except (OSError, ImportError, AttributeError) as exc:
                warnings.append('OMML fallback unavailable: ' + str(exc))
        content_width = (doc.sections[0].page_width - doc.sections[0].left_margin - doc.sections[0].right_margin) / 12700
        if plan:
            # Preserve native long displays by giving them a full-width section
            # before considering the existing page-width fallback.
            for i, block in enumerate(blocks):
                fid = block.get('formula_id')
                if block.get('type') != 'formula':
                    continue
                if fid not in nodes or _formula_width(lookup[fid]['latex'], nodes[fid]) > plan.available(2) * .80:
                    plan.columns[i] = 1
        layouts, layout_warnings = _fit_display_equations(
            formulas, nodes, executable if engine == 'pandoc' else None, reference, work, content_width)
        warnings.extend(layout_warnings)
    _math_font([node for group in nodes.values() for node in group])
    counts = dict(total=0, inline=0, display=0, native=0, native_inline=0, native_display=0, image=0, missing=0)
    used = set()
    manifest = []

    def emit_math(paragraph, formula_id, inline=False):
        counts['total'] += 1
        counts['inline' if inline else 'display'] += 1
        used.add(formula_id)
        formula = lookup.get(formula_id)
        if not formula:
            counts['missing'] += 1
            paragraph.add_run(f'[Missing formula: {formula_id}]')
            warnings.append(f'Formula {formula_id}: reference has no formula record')
            return
        if formula_id in nodes:
            emitted = []
            for node in nodes[formula_id]:
                copied = copy.deepcopy(node)
                paragraph._p.append(copied)
                emitted.append(copied)
                counts['native'] += 1
                counts['native_inline' if inline else 'native_display'] += 1
            manifest.append({'formula_id': formula_id, 'kind': 'native', 'nodes': emitted})
        elif _image(paragraph, formula.get('crop'), formula.get('bbox'), inline, available / 72):
            counts['image'] += 1
            manifest.append({'formula_id': formula_id, 'kind': 'image', 'nodes': []})
            warnings.append(f'Formula {formula_id}: source crop exported; formula is not editable')
        else:
            counts['missing'] += 1
            manifest.append({'formula_id': formula_id, 'kind': 'missing', 'nodes': []})
            paragraph.add_run(f'[Formula unavailable: {formula_id}; review source PDF]')
            warnings.append(f'Formula {formula_id}: native math and source crop unavailable')

    def emit_runs(paragraph, payload):
        if payload.get('runs'):
            for run in payload['runs']:
                if run.get('type') == 'math':
                    emit_math(paragraph, run.get('formula_id'), inline=True)
                elif run.get('type') == 'text':
                    text_run = paragraph.add_run(str(run.get('text') or ''))
                    if run.get('bold'):
                        text_run.bold = True
                    if run.get('italic'):
                        text_run.italic = True
                else:
                    warnings.append('Unsupported paragraph run type: ' + str(run.get('type')))
        else:
            paragraph.add_run(str(payload.get('text') or ''))

    def display(block):
        formula = lookup.get(block.get('formula_id'), {})
        paragraph = doc.add_paragraph(style='Display Equation')
        list_number = block.get('list_number') or formula.get('list_number')
        number = block.get('equation_number') or block.get('number') or formula.get('equation_number') or formula.get('number')
        if not number:
            match = re.search(r'\\tag\*?\{([^{}]+)\}', str(formula.get('latex') or ''))
            number = '(' + match.group(1) + ')' if match else None
        if list_number:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
            paragraph.paragraph_format.left_indent = Cm(0)
            number_run = paragraph.add_run(str(list_number) + ' ')
            layout = layouts.get(formula.get('id'), {})
            rows = layout.get('rows') or []
            if layout.get('method') == 'safe_top_level_breaks' and len(rows) > 1:
                position = OxmlElement('w:position')
                position.set(qn('w:val'), str(min(36, 9 * (len(rows) - 1))))
                number_run._r.get_or_add_rPr().append(position)
        elif number:
            paragraph.paragraph_format.tab_stops.add_tab_stop(Pt(available / 2), WD_TAB_ALIGNMENT.CENTER)
            paragraph.paragraph_format.tab_stops.add_tab_stop(Pt(available), WD_TAB_ALIGNMENT.RIGHT)
            paragraph.add_run('\t')
        else:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        emit_math(paragraph, block.get('formula_id'), inline=False)
        if number and not list_number:
            paragraph.add_run('\t' + str(number))

    current_columns = 1
    available = content_width
    panel_groups = {}
    if plan:
        for member, root in plan.panels.items():
            panel_groups.setdefault(root, [root]).append(member)
    emitted_panels = {}
    for block_index, block in enumerate(blocks):
        if plan and plan.columns[block_index] != current_columns:
            current_columns = plan.columns[block_index]
            plan.switch(doc, current_columns)
            available = plan.available(current_columns)
        kind = block.get('type')
        if kind == 'heading':
            paragraph = doc.add_paragraph(style=f"Heading {max(1, min(9, int(block.get('level') or 1)))}")
            emit_runs(paragraph, block)
        elif kind == 'paragraph':
            paragraph = doc.add_paragraph()
            emit_runs(paragraph, block)
            next_block = blocks[block_index + 1] if block_index + 1 < len(blocks) else {}
            runs = block.get('runs') or []
            label = (''.join(str(run.get('text') or '') for run in runs)
                     if runs and all(run.get('type') == 'text' for run in runs)
                     else str(block.get('text') or '') if not runs else '').strip()
            raw_label = str(block.get('text') or '').strip()
            if re.match(r'(?i)algorithm\s+\d+\s*:', raw_label):
                # Algorithms are often represented as one paragraph with
                # explicit line breaks. Keep the caption and pseudocode
                # together so Word does not strand a few result lines on a
                # mostly empty page. Compact line spacing also lets a typical
                # algorithm fit on one page after the paragraph moves.
                paragraph.paragraph_format.keep_together = True
                paragraph.paragraph_format.line_spacing = 1.0
                paragraph.paragraph_format.space_after = Pt(4)
            if (next_block.get('type') == 'formula' and len(label) <= 40
                    and re.fullmatch(r'[^\n。！？!?]+[:：]', label)):
                paragraph.paragraph_format.keep_with_next = True
        elif kind == 'formula':
            display(block)
        elif kind == 'code':
            lines = [
                {'number': str(line.get('number') or ''),
                 'text': str(line.get('text') or '')}
                for line in block.get('lines') or []
            ]
            if not lines:
                lines = [{'number': '', 'text': value}
                         for value in str(block.get('text') or '').splitlines()]
            if not lines:
                lines = [{'number': '', 'text': ''}]
            table = doc.add_table(rows=len(lines), cols=2)
            table.style = 'Table Grid'
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            table.autofit = False
            layout = table._tbl.tblPr.find(qn('w:tblLayout'))
            if layout is None:
                layout = OxmlElement('w:tblLayout')
                table._tbl.tblPr.append(layout)
            layout.set(qn('w:type'), 'fixed')
            _code_borders(table)
            widths = (Cm(1.0), Cm(15.0))
            for column_index, width in enumerate(widths):
                table.columns[column_index].width = width
            for row_index, line in enumerate(lines):
                row_properties = table.rows[row_index]._tr.get_or_add_trPr()
                row_properties.append(OxmlElement('w:cantSplit'))
                for column_index, value in enumerate((line['number'], line['text'])):
                    cell = table.cell(row_index, column_index)
                    cell.width = widths[column_index]
                    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
                    _compact_cell_margins(cell, 24)
                    _shade_cell(cell, 'F3F5F7' if column_index else 'E8EDF3')
                    paragraph = cell.paragraphs[0]
                    paragraph.paragraph_format.space_before = Pt(0)
                    paragraph.paragraph_format.space_after = Pt(0)
                    paragraph.paragraph_format.line_spacing = 1.0
                    if column_index == 0:
                        paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                    run = paragraph.add_run(value)
                    run.font.name = 'Consolas'
                    run.font.size = Pt(8)
                    fonts = run._r.get_or_add_rPr().find(qn('w:rFonts'))
                    if fonts is None:
                        fonts = OxmlElement('w:rFonts')
                        run._r.get_or_add_rPr().append(fonts)
                    for key in ('ascii', 'hAnsi', 'eastAsia'):
                        fonts.set(qn('w:' + key), 'Consolas')
            doc.add_paragraph().paragraph_format.space_after = Pt(0)
        elif kind == 'table':
            rows = block.get('rows') or []
            if block.get('caption'):
                p = doc.add_paragraph(str(block['caption']), style='Caption')
                p.paragraph_format.keep_with_next = True
            if not rows:
                warnings.append(f"Table {block.get('id', '?')}: empty rows")
                continue
            columns = max(sum(max(1, int(c.get('colspan') or 1)) for c in row) for row in rows)
            dense = columns >= 12 or current_columns == 2
            compact_size = 6 if columns >= 18 else 7 if columns >= 12 else 8 if dense else None
            table = doc.add_table(rows=len(rows), cols=max(columns, 1))
            table.style = 'Table Grid'
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            table.autofit = not dense
            if dense:
                layout = table._tbl.tblPr.find(qn('w:tblLayout'))
                if layout is None:
                    layout = OxmlElement('w:tblLayout')
                    table._tbl.tblPr.append(layout)
                layout.set(qn('w:type'), 'fixed')
            for column in table.columns:
                column.width = Pt(available / max(columns, 1))
            if plan:
                # Word's default tcW uses the *page* width even in a column.
                for row in table.rows:
                    for cell in row.cells:
                        cell.width = Pt(available / max(columns, 1))
            occupied = set()
            for row_index, row in enumerate(rows):
                properties = table.rows[row_index]._tr.get_or_add_trPr()
                properties.append(OxmlElement('w:cantSplit'))
                if row_index == 0:
                    properties.append(OxmlElement('w:tblHeader'))
                column_index = 0
                for payload in row:
                    while (row_index, column_index) in occupied:
                        column_index += 1
                    if column_index >= columns:
                        warnings.append('Table cell exceeds declared grid; review source table')
                        break
                    colspan = min(max(1, int(payload.get('colspan') or 1)), columns - column_index)
                    rowspan = min(max(1, int(payload.get('rowspan') or 1)), len(rows) - row_index)
                    cell = table.cell(row_index, column_index)
                    if colspan > 1 or rowspan > 1:
                        cell = cell.merge(table.cell(row_index + rowspan - 1, column_index + colspan - 1))
                    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
                    if dense:
                        _compact_cell_margins(cell)
                    paragraph = cell.paragraphs[0]
                    paragraph.paragraph_format.space_after = Pt(0 if dense else 3)
                    paragraph.paragraph_format.line_spacing = 1.0 if dense else 1.15
                    emit_runs(paragraph, payload)
                    if dense:
                        for run in paragraph.runs:
                            run.font.size = Pt(compact_size)
                    if row_index == 0:
                        for run in paragraph.runs:
                            run.bold = True
                    for row_offset in range(rowspan):
                        for col_offset in range(colspan):
                            occupied.add((row_index + row_offset, column_index + col_offset))
                    column_index += colspan
            _academic_three_line_borders(table)
            doc.add_paragraph().paragraph_format.space_after = Pt(0)
        elif kind == 'figure':
            if plan and block_index in plan.panels:
                root = plan.panels[block_index]
                paragraph = emitted_panels[root]
            else:
                root = block_index
                paragraph = doc.add_paragraph()
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                if plan and len(panel_groups.get(root, [])) > 1:
                    emitted_panels[root] = paragraph
            max_panel_width = available / 72 / len(panel_groups.get(root, [root]))
            last_panel = max(panel_groups.get(root, [root]))
            next_block = blocks[last_panel + 1] if last_panel + 1 < len(blocks) else {}
            paragraph.paragraph_format.keep_with_next = bool(block.get('caption')) or (
                next_block.get('type') == 'paragraph'
                and str(next_block.get('text') or '').strip().lower().startswith(('figure ', 'fig. ')))
            if not _image(paragraph, block.get('image'), block.get('bbox'), max_width=max_panel_width):
                paragraph.add_run(f"[Figure unavailable: {block.get('id', '?')}]")
                warnings.append(f"Figure {block.get('id', '?')}: image unavailable")
            if block.get('caption'):
                doc.add_paragraph(str(block['caption']), style='Caption')
        else:
            warnings.append('Unsupported block type: ' + str(kind))
            if block.get('text'):
                doc.add_paragraph(str(block['text']))
    for formula in formulas:
        if formula['id'] not in used:
            warnings.append(f"Formula {formula['id']}: no position in block stream; appended for review")
            if plan and current_columns == 2:
                plan.switch(doc, 1)
                current_columns = 1
                available = content_width
            display({'formula_id': formula['id']})
    # Atomic replacement prevents interrupted reexports from corrupting prior output.
    handle, temporary = tempfile.mkstemp(prefix=output.stem + '-', suffix='.docx', dir=str(output.parent))
    os.close(handle)
    try:
        for entry in manifest:
            entry['paths'] = [node.getroottree().getpath(node) for node in entry.pop('nodes')]
        doc.save(temporary)
        with ZipFile(temporary) as archive:
            root = etree.fromstring(archive.read('word/document.xml'))
        actual = len(root.xpath('//m:oMath', namespaces=NS))
        if actual != counts['native']:
            raise RuntimeError('Saved DOCX equation count does not match emitted native equations')
        for entry in manifest:
            for path in entry['paths']:
                found = root.xpath(path, namespaces=NS)
                if len(found) != 1 or found[0].tag != qn('m:oMath'):
                    raise RuntimeError('Saved DOCX formula path does not match emitted equation')
        with open(temporary, 'rb') as stream:
            docx_sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
        os.replace(temporary, output)
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()
    current_quality = summarize(dict(document, export={'equations': counts}))
    warnings.extend(current_quality['warnings'])
    return {'out': str(output), 'engine': engine, 'equations': counts, 'emitted_omml': actual, 'omath': actual,
            'formula_manifest': manifest, 'docx_sha256': docx_sha256,
            'display_layout': layouts,
            'warnings': list(dict.fromkeys(warnings)), 'accuracy_proven': False,
            'quality': current_quality}
