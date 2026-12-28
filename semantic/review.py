"""Explicit human formula review, with atomic semantic document persistence."""
import json
import os
import re
import tempfile
from pathlib import Path

MAX_LATEX_LENGTH = 20000
FORMULA_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')
_UNSAFE = re.compile(r'\\(?:input|include|write|openout|read|usepackage|documentclass|href|url|html|includegraphics|def|gdef|newcommand)\b', re.I)


def validate_review_input(formula_id, latex=None, keep_image=False):
    if not isinstance(formula_id, str) or not FORMULA_ID.fullmatch(formula_id):
        raise ValueError('公式 ID 不合法')
    if not isinstance(keep_image, bool):
        raise ValueError('keep_image 必须是布尔值')
    if keep_image:
        return
    if not isinstance(latex, str) or not latex.strip() or len(latex) > MAX_LATEX_LENGTH:
        raise ValueError('LaTeX 不能为空且最多 20000 字符')
    if any(ord(c) < 32 and c not in '\n\r\t' for c in latex) or _UNSAFE.search(latex):
        raise ValueError('LaTeX 含不支持的控制命令')
    depth = 0
    for char in re.sub(r'\\[{}]', '', latex):
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
        if depth < 0:
            raise ValueError('LaTeX 花括号未配对')
    if depth:
        raise ValueError('LaTeX 花括号未配对')


def review_formula(ir_path, formula_id, latex=None, keep_image=False):
    """Record a user confirmation. This never proves recognition accuracy."""
    validate_review_input(formula_id, latex, keep_image)
    path = Path(ir_path)
    document = json.loads(path.read_text(encoding='utf-8'))
    matches = [f for f in document.get('formulas', []) if f.get('id') == formula_id]
    if len(matches) != 1:
        raise ValueError('公式不存在或 ID 重复')
    formula = matches[0]
    formula['reviewed'] = True
    if keep_image:
        formula['status'] = 'image'
        formula['checks'] = dict(formula.get('checks') or {}, human_keep_image=True)
    else:
        from semantic.quality import validate_formula
        formula['latex'] = latex.strip()
        formula['status'] = 'review'
        formula['checks'] = dict(formula.get('checks') or {}, human_keep_image=False)
        verdict = validate_formula(formula)
        formula.update({k: verdict[k] for k in ('status', 'checks', 'latex') if k in verdict})
        if formula.get('status') != 'accepted':
            raise ValueError('公式未通过结构检查，请修改 LaTeX 或保留原图')
    from semantic.quality import summarize
    document['quality'] = summarize(document)
    exported = document.get('export') or {}
    if isinstance(exported.get('emitted_omml'), int):
        document['quality']['export'] = {'native_formulas': exported['emitted_omml']}
    # Any formula edit requires a subsequent export to refresh actual OMML counts.
    document['quality']['export_stale'] = True
    fd, temp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.remove(temp)
    return document
