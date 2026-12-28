"""Independent local candidates; agreement never certifies mathematical accuracy."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .quality import formula_comparison_key


def compare_formulas(document, work_dir, recognizer=None):
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    selected = [f for f in document.get('formulas', [])
                if f.get('crop_scope', 'formula') == 'formula'
                and re.search(r'\\(?:frac|sqrt|sum|int|begin|lim|alpha|beta|gamma|delta|epsilon|theta|lambda|mu|pi|sigma|phi|psi|omega|Gamma|Delta|Theta|Lambda|Sigma|Phi|Psi|Omega)|[_^]', f.get('latex', ''))]
    if not selected:
        return document
    warnings = document.setdefault('quality', {}).setdefault('warnings', [])
    timing = None
    try:
        if recognizer is None:
            python = os.environ.get('ZHIJIAN_FORMULA_PYTHON')
            if not python or not Path(python).is_file():
                warnings.append('Independent formula recognizer is unavailable; candidates remain unverified.')
                return document
            request = work / 'secondary-request.json'
            timing_path = work / 'secondary-timing.json'
            for old_result in (timing_path, work / 'secondary-results.json', work / 'secondary-errors.json'):
                old_result.unlink(missing_ok=True)
            request.write_text(json.dumps([{'id': f['id'], 'crop': f.get('crop')} for f in selected]), encoding='utf-8')
            worker = Path(__file__).resolve().parents[1] / 'scripts' / 'formula_worker.py'
            result = subprocess.run([python, str(worker), str(request)], capture_output=True,
                                    encoding='utf-8', errors='replace', timeout=max(120, min(900, len(selected)*30)))
            (work/'secondary.log').write_text(result.stdout+'\n'+result.stderr, encoding='utf-8')
            if result.returncode:
                raise RuntimeError('Independent formula recognition failed; see secondary.log')
            candidates = json.loads((work/'secondary-results.json').read_text(encoding='utf-8'))
            error_path = work / 'secondary-errors.json'
            errors = json.loads(error_path.read_text(encoding='utf-8')) if error_path.is_file() else {}
            if timing_path.is_file():
                timing = json.loads(timing_path.read_text(encoding='utf-8'))
        else:
            recognized = recognizer(selected)
            if isinstance(recognized, tuple) and len(recognized) == 2:
                candidates, errors = recognized
            else:
                candidates, errors = recognized, {}
        candidates = candidates or {}
        errors = errors or {}
        for formula in selected:
            if not candidates.get(formula['id']) and formula['id'] not in errors:
                errors[formula['id']] = 'Independent recognizer returned no result'
        for formula in selected:
            candidate = candidates.get(formula['id'])
            if not candidate:
                error = errors.get(formula['id'])
                if error:
                    formula.setdefault('checks', {})['secondary_error'] = str(error)
                continue
            formula.setdefault('candidates', []).append({'engine': 'PP-FormulaNet_plus-L', 'latex': candidate})
            checks = formula.setdefault('checks', {})
            checks['model_disagreement'] = (formula_comparison_key(candidate)
                                            != formula_comparison_key(formula['latex']))
            checks['secondary_compared'] = True
            if checks['model_disagreement']:
                # Preserve the model candidate and require explicit adjudication;
                # source overlap is not sufficient to hide a recognizer conflict.
                checks['auto_accept_verified'] = False
                checks.pop('auto_accept_rule', None)
                if formula.get('status') == 'accepted' and formula.get('reviewed') is not True:
                    formula['status'] = 'review'
        if errors:
            warnings.append(f'Independent formula recognition failed for {len(errors)} formula(s); see checks.secondary_error.')
        document['quality']['secondary'] = {'requested': len(selected), 'returned': len(candidates),
                                            'failed': len(errors)}
        if isinstance(timing, dict):
            document['quality']['secondary']['timing'] = timing
    except Exception as exc:
        warnings.append('Independent formula recognition unavailable: '+str(exc))
    return document
