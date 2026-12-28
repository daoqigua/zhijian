"""Conservative formula checks. Successful compilation is never accuracy evidence."""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

_COMMANDS = set(r'''frac dfrac tfrac cfrac binom dbinom tbinom sqrt root left right middle
begin end text textrm textbf textit operatorname mathrm mathbf mathit mathbb mathcal mathsf
mathtt mathscr boldsymbol bm overline underline overbrace underbrace overset underset
stackrel substack sum prod coprod int iint iiint oint lim min max inf sup arg argmax argmin
sin cos tan cot sec csc sinh cosh tanh arcsin arccos arctan log ln exp det dim ker gcd hom mod bmod pmod
displaystyle textstyle scriptstyle scriptscriptstyle limits nolimits nonumber notag tag
label quad qquad hspace vspace phantom hphantom vphantom boxed cancel bcancel xcancel
color textcolor mathop mathord mathrel mathbin mathopen mathclose mathpunct
alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda mu
nu xi pi varpi rho varrho sigma varsigma tau upsilon phi varphi chi psi omega
Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega
cdot times div pm mp le leq ge geq ne neq approx sim simeq equiv in notin ni subset
subseteq supset supseteq cup cap land lor neg forall exists partial nabla infty ell
ldots cdots vdots ddots to mapsto rightarrow leftarrow Rightarrow Leftarrow Leftrightarrow
leftrightarrow implies iff sin^{-1} percent degree angle langle rangle lvert rvert lVert rVert
vert Vert big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr
hat widehat bar vec dot ddot tilde widetilde breve check acute grave primes
underleftarrow underrightarrow overleftarrow overrightarrow support setminus emptyset
top bot perp parallel ast star circ bullet otimes oplus oslash odot hbar Re Im
'''.split())
_ENVIRONMENTS = set('matrix pmatrix bmatrix Bmatrix vmatrix Vmatrix smallmatrix array cases dcases rcases '
                    'aligned alignedat gathered split equation equation* align align* alignat alignat* '
                    'gather gather* multline multline* displaymath eqnarray eqnarray*'.split())
_FORBIDDEN = {'input', 'include', 'includegraphics', 'write', 'openout', 'read', 'catcode', 'def',
              'gdef', 'edef', 'newcommand', 'renewcommand', 'usepackage', 'documentclass', 'href', 'url'}


def formula_comparison_key(latex):
    """Canonicalize presentation-only TeX differences for candidate comparison.

    This key is deliberately conservative: it removes sizing, spacing and
    empty-limit syntax, while preserving operators, accents, grouping and
    mathematical symbols that can change meaning. It is used only to decide
    whether a second candidate needs review; it never certifies correctness.
    """
    value = str(latex or '')
    value = re.sub(r'\\(?:left|right|middle|bigg?|Bigg?|bigl|bigr|Bigl|Bigr|'
                   r'biggl|biggr|Biggl|Biggr)', '', value)
    value = re.sub(r'\\(?:quad|qquad|enspace|,|;|:|!)', '', value)
    value = re.sub(r'\\hspace\{[^{}]*\}', '', value)
    value = value.replace(r'\limits_{}^{}', '')
    value = value.replace(r'\limits^{}_{}', '')
    value = re.sub(r'\\limits(?=(?:_|\^)?\{\})', '', value)
    value = re.sub(r'\\operatorname\*?\{([^{}]*)\}',
                   lambda m: r'\operatorname{' + re.sub(r'\s+', '', m.group(1)) + '}', value)
    value = re.sub(r'\\mathrm\{([\[\]()])\}', r'\1', value)
    value = value.replace(r'\prime', "'")
    value = value.replace("^{'}", "'")
    value = re.sub(r'^\d+\.(?=[^\d])', '', value)
    value = re.sub(r'\s+', '', value).rstrip('.,;')
    return value


def qualify_requirements(evidence):
    """Validate external qualification evidence without trusting its narrative.

    Release qualification additionally requires a verified evidence artifact
    bound to this exact source PDF (SHA-256); the numeric thresholds alone are
    not sufficient.
    """
    coverage = evidence.get('correct_editable_coverage')
    precision = evidence.get('auto_accept_precision')
    evidence_ref = evidence.get('evidence')
    valid = (isinstance(coverage, (int, float)) and isinstance(coverage, bool) is False
             and isinstance(precision, (int, float)) and isinstance(precision, bool) is False)
    if valid and (not 0 <= coverage <= 1 or not 0 <= precision <= 1):
        return False
    return bool(valid and evidence.get('held_out') is True and evidence_ref
                and coverage >= .95 and precision >= .99
                and evidence.get('evidence_verified') is True and evidence.get('source_sha256'))


@lru_cache(maxsize=1)
def _known_commands():
    known = set(_COMMANDS)
    try:
        from latex2mathml import commands, symbols_parser
        known.update(k[1:] for k in symbols_parser.SYMBOLS if k.startswith('\\'))
        known.update(v[1:] for v in vars(commands).values() if isinstance(v, str) and v.startswith('\\'))
    except ImportError:
        pass
    return frozenset(known)


def _syntax_errors(latex):
    errors = []
    if not latex or latex.lower() in {'none', 'null', 'unk', 'unknown', 'nan', '[unk]'}:
        return ['Empty or unknown formula']
    if len(latex) > 20000 or '\x00' in latex or 'object Object' in latex:
        errors.append('Unusable formula payload')
    depth = 0
    for token in re.finditer(r'\\.|[{}]', latex, flags=re.S):
        if token.group() == '{':
            depth += 1
        elif token.group() == '}':
            depth -= 1
            if depth < 0:
                errors.append('Unbalanced braces')
                break
    if depth != 0:
        errors.append('Unbalanced braces')
    stack = []
    for token in re.finditer(r'\\(begin|end)\s*\{([^{}]+)\}', latex):
        operation, environment = token.groups()
        if environment not in _ENVIRONMENTS:
            errors.append('Unknown environment: ' + environment)
        if operation == 'begin':
            stack.append(environment)
        elif not stack or stack.pop() != environment:
            errors.append('Unbalanced environments')
    if stack:
        errors.append('Unbalanced environments')
    # Consume row separators (\\) and escaped symbols as whole tokens, so the
    # second slash of a matrix separator cannot be misread as a command.
    commands = [m.group(1) for m in re.finditer(r'\\(?:([A-Za-z]+)|.)', latex, re.S) if m.group(1)]
    for command in sorted(set(commands) - _known_commands() | (set(commands) & _FORBIDDEN)):
        errors.append('Unknown or unsafe command: \\' + command)
    if re.search(r'([+*=<>?])\1{4,}', latex) or re.search(r'(\\[A-Za-z]+)(?:\s*\1){15,}', latex):
        errors.append('Repeated garbage tokens')
    if not re.search(r'[\w\u0080-\uffff]', latex):
        errors.append('No meaningful formula content')
    return list(dict.fromkeys(errors))


def validate_formula(formula: dict) -> dict:
    """Return status/checks/latex without modifying the input or rewriting symbols.

    `reviewed` is exclusively a human action. Independent validation requires a
    named external evidence source; neither agreement nor syntax supplies it.
    """
    latex = str(formula.get('latex') or '').strip()
    errors = _syntax_errors(latex)
    checks = dict(formula.get('checks') or {})
    alternatives = {formula_comparison_key(c.get('latex'))
                    for c in formula.get('candidates', []) if c.get('latex')}
    if latex:
        alternatives.add(formula_comparison_key(latex))
    independent = checks.get('independently_validated') is True and bool(checks.get('validation_source'))
    reviewed = formula.get('reviewed') is True
    explicit_image = (formula.get('status') == 'image'
                      and (reviewed or checks.get('human_keep_image') is True))
    blocked = (checks.get('model_disagreement') is True
               or any(str(candidate.get('latex') or '').strip() != latex
                      for candidate in formula.get('candidates', [])
                      if candidate.get('latex')))
    automatic = (formula.get('status') == 'accepted'
                 and checks.get('auto_accept_verified') is True
                 and checks.get('auto_accept_rule') == 'pdf_text_contiguous_v1'
                 and not reviewed and not blocked)
    checks.update(syntax_valid=not errors, syntax_errors=errors,
                  model_disagreement=len(alternatives) > 1,
                  human_reviewed=reviewed,
                  accuracy_proven=bool((reviewed or independent) and not errors))
    if errors or explicit_image:
        status = 'image'
    elif reviewed or independent or automatic:
        status = 'accepted'
    else:
        status = 'review'
    return {'status': status, 'checks': checks, 'latex': latex}


def apply_auto_acceptance(formula: dict, text_evidence: dict) -> dict:
    """Accept only exact PDF-text evidence; model agreement is not evidence."""
    verdict = validate_formula(formula)
    checks = dict(verdict['checks'])
    evidence = {
        'score': text_evidence.get('score'),
        'method': text_evidence.get('method'),
    }
    accepted = (verdict['status'] != 'image'
                and checks.get('syntax_valid') is True
                and evidence['score'] == 1
                and evidence['method'] == 'exact-subseq'
                and formula.get('crop_scope') != 'parent_block'
                and checks.get('source_region_localized') is not False
                and checks.get('source_region_uncertain') is not True
                and checks.get('model_disagreement') is not True)
    checks.update(auto_accept_verified=accepted,
                  accuracy_proven=False,
                  text_layer_match=evidence)
    if accepted:
        checks['auto_accept_rule'] = 'pdf_text_contiguous_v1'
        verdict['status'] = 'accepted'
    else:
        checks.pop('auto_accept_rule', None)
        verdict['status'] = 'review' if verdict['status'] == 'accepted' else verdict['status']
    verdict['checks'] = checks
    return verdict


def summarize(document: dict) -> dict:
    """Report every formula, including inline and image-only entries, once."""
    counts = dict(total=0, inline=0, display=0, accepted=0, review=0, image=0, source_region_uncertain=0)
    warnings = list(document.get('source_warnings') or [])
    for formula in document.get('formulas', []):
        result = validate_formula(formula)
        counts['total'] += 1
        counts['inline' if formula.get('inline') else 'display'] += 1
        if result['checks'].get('source_region_uncertain'):
            counts['source_region_uncertain'] += 1
            warnings.append(f"Formula {formula.get('id', '?')}: source region is uncertain; compare parent line crop")
        counts[result['status']] += 1
        if result['checks']['model_disagreement']:
            warnings.append(f"Formula {formula.get('id', '?')}: model disagreement; compare with source crop")
    quality = document.get('quality') or {}
    evidence = quality.get('qualification') or {}
    # The IR is user-editable; its evidence_verified flag cannot establish
    # artifact integrity or bind the evidence to the current document.
    qualified = False
    if not qualified:
        warnings.append('Model quality is not externally qualified on a held-out benchmark; accuracy is unproven')
    if counts['review']:
        warnings.append(f"{counts['review']} formula(s) need human review against source crops")
    if counts['image']:
        warnings.append(f"{counts['image']} formula(s) retain source images and are not editable")
    exported = (document.get('export') or {}).get('equations') or {}
    if not isinstance(exported, dict):
        exported = {}
    stale_export = quality.get('export_stale') is True
    if exported.get('missing'):
        warnings.append(f"{exported['missing']} exported formula occurrence(s) are missing; inspect source PDF")
    if exported.get('image'):
        warnings.append(f"{exported['image']} exported formula occurrence(s) use source crops")
    grade = 'failed' if quality.get('fatal_errors') or exported.get('missing') else (
        'passed' if qualified and not stale_export and not counts['review']
        and not counts['image'] and not exported.get('image') else 'review')
    return {'grade': grade, 'counts': counts, 'warnings': warnings,
            'export_stale': stale_export,
            'secondary': dict(quality.get('secondary') or {}),
            'secondary_review_skipped': any('交叉识别已跳过' in warning for warning in warnings),
            'accepted_candidate_coverage': counts['accepted'] / counts['total'] if counts['total'] else None,
            'accuracy': None, 'model_qualified': qualified,
            'qualification': evidence, 'fatal_errors': quality.get('fatal_errors') or [],
            'denominator': 'all formula records, including inline, display and image formulas'}


def render_formula_preview(formula: dict, output_path: str | Path) -> dict:
    """Best-effort local MathText preview; rendering does not validate accuracy."""
    result = validate_formula(formula)
    if not result['checks']['syntax_valid']:
        return {'ok': False, 'warning': 'Invalid LaTeX; use the retained source crop'}
    try:
        from matplotlib.mathtext import math_to_image
        from matplotlib.font_manager import FontProperties
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        math_to_image('$' + result['latex'] + '$', str(target), dpi=170,
                      prop=FontProperties(size=14), format='png')
        return {'ok': True, 'path': str(target), 'accuracy_proven': False}
    except Exception as exc:
        return {'ok': False, 'warning': f'Preview unavailable ({type(exc).__name__}); use the retained source crop'}
