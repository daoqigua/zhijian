#!/usr/bin/env python3
"""Free local semantic conversion and confirmed formula re-export."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('input', nargs='?')
    ap.add_argument('--out')
    ap.add_argument('--engine', choices=['paddle', 'docling'], default='paddle')
    ap.add_argument('--device', choices=['auto', 'cuda', 'cpu'], default='auto')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--review')
    ap.add_argument('--formula-id')
    ap.add_argument('--latex')
    ap.add_argument('--keep-image', action='store_true')
    ap.add_argument('--reexport', action='store_true')
    args = ap.parse_args(argv)
    try:
        from semantic.pipeline import atomic_json, convert, result_for_document
        if args.review:
            ir_path = Path(args.review).resolve()
            if args.formula_id:
                from semantic.review import review_formula
                document = review_formula(ir_path, args.formula_id, latex=args.latex,
                                          keep_image=args.keep_image)
            else:
                document = json.loads(ir_path.read_text(encoding='utf-8'))
            output = Path(args.out).resolve() if args.out else ir_path.with_suffix('').with_suffix('.docx')
            from semantic.pipeline import validate_output_path
            source = document.get('source') or {}
            validate_output_path(output, [ir_path, source.get('path'), source.get('original_path')])
            if args.reexport:
                from semantic.export import export_docx
                from semantic.quality import summarize, validate_formula
                for formula in document.get('formulas', []):
                    verdict = validate_formula(formula)
                    formula.update({key: verdict[key] for key in ('status', 'checks', 'latex')})
                document['export'] = export_docx(document, output)
                document.setdefault('quality', {})['export_stale'] = False
                document['quality'] = summarize(document)
                document['quality']['export'] = {'native_formulas': int(document['export'].get('emitted_omml', 0))}
                atomic_json(ir_path, document)
            result = result_for_document(document, output, ir_path)
        elif args.input and args.out:
            result = convert(args.input, args.out, engine=args.engine, device=args.device)
        else:
            raise ValueError('转换需要 INPUT --out OUTPUT；复核使用 --review IR_JSON。')
    except Exception as exc:
        result = {'ok': False, 'route': 'semantic', 'refuse': str(exc),
                  'error_type': type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
