"""Evidence from the PDF text layer for conservative automatic acceptance."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher


LATEX_COMMANDS = {
    "alpha": "a", "beta": "b", "gamma": "g", "delta": "d", "epsilon": "e",
    "varepsilon": "e", "zeta": "z", "eta": "h", "theta": "t", "iota": "i",
    "kappa": "k", "lambda": "l", "mu": "m", "nu": "n", "xi": "x", "pi": "p",
    "rho": "r", "sigma": "s", "tau": "t", "upsilon": "u", "phi": "f",
    "varphi": "f", "chi": "c", "psi": "y", "omega": "w", "Gamma": "G",
    "Delta": "D", "Theta": "T", "Lambda": "L", "Xi": "X", "Pi": "P",
    "Sigma": "S", "Upsilon": "U", "Phi": "F", "Psi": "Y", "Omega": "W",
    "times": "*", "cdot": "*", "pm": "+", "mp": "+", "leq": "<", "le": "<",
    "geq": ">", "ge": ">", "neq": "!", "ne": "!", "approx": "~", "sim": "~",
    "infty": "inf", "partial": "d", "nabla": "V", "sum": "sum", "prod": "prod",
    "int": "int", "oint": "int", "sqrt": "root", "log": "log", "ln": "log",
    "exp": "exp", "sin": "sin", "cos": "cos", "tan": "tan", "max": "max",
    "min": "min", "argmax": "max", "argmin": "min", "mathbb": "",
    "mathcal": "", "mathbf": "", "mathrm": "", "mathit": "", "mathsf": "",
    "mathtt": "", "text": "", "operatorname": "", "left": "", "right": "",
    "big": "", "Big": "", "bigg": "", "Bigg": "", "quad": " ", "qquad": " ",
    "propto": "a", "rightarrow": ">", "to": ">", "leftrightarrow": "<>",
    "in": "in", "notin": "!", "subset": "c", "subseteq": "c", "cup": "U",
    "cap": "n", "emptyset": "o", "varnothing": "o", "forall": "V",
    "exists": "E", "neg": "!", "lnot": "!", "land": "^", "lor": "v",
    "frac": "", "dfrac": "", "tfrac": "", "hat": "", "bar": "", "vec": "",
    "tilde": "", "dot": "", "ddot": "", "overline": "", "underline": "",
    "widehat": "", "widetilde": "", "overrightarrow": "", "label": "",
    "tag": "", "nonumber": "", "limits": "", "displaystyle": "",
    "ldots": "", "cdots": "", "vdots": "", "ddots": "", "dots": "",
}

CHARACTER_MAP = {
    "α": "a", "β": "b", "γ": "g", "δ": "d", "ϵ": "e", "ε": "e", "ζ": "z",
    "η": "h", "θ": "t", "ι": "i", "κ": "k", "λ": "l", "μ": "m", "ν": "n",
    "ξ": "x", "π": "p", "ρ": "r", "σ": "s", "ς": "s", "τ": "t", "υ": "u",
    "φ": "f", "ϕ": "f", "χ": "c", "ψ": "y", "ω": "w", "Γ": "G", "∆": "D",
    "Δ": "D", "Θ": "T", "Λ": "L", "Ξ": "X", "Π": "P", "Σ": "S", "Υ": "U",
    "Φ": "F", "Ψ": "Y", "Ω": "W", "∇": "V", "∂": "d", "∞": "inf",
    "≤": "<", "≥": ">", "≠": "!", "≈": "~", "∼": "~", "∈": "in",
    "×": "*", "·": "*", "−": "-", "–": "-", "—": "-", "ℓ": "l",
    "ı": "i", "ȷ": "j",
}


def _strip_accents(character):
    return "".join(c for c in unicodedata.normalize("NFD", character)
                   if not unicodedata.combining(c))


def normalize_word(word):
    chars = []
    for character in _strip_accents(str(word)):
        for mapped in CHARACTER_MAP.get(character, character):
            category = unicodedata.category(mapped)
            if category.startswith(("L", "N")):
                chars.append(mapped.lower())
    return "".join(chars)


def normalize_latex(latex):
    value = re.sub(
        r"\\[a-zA-Z]+",
        lambda match: "\x00" + LATEX_COMMANDS.get(match.group(0)[1:],
                                                  " " + match.group(0)[1:] + " ") + "\x00",
        str(latex),
    )
    value = value.replace("\x00", " ").replace("^", " ").replace("_", " ")
    result = []
    for character in _strip_accents(value):
        for mapped in CHARACTER_MAP.get(character, character):
            category = unicodedata.category(mapped)
            if category.startswith(("L", "N")):
                result.append(mapped.lower())
            elif mapped in "{}()[]|/*=+-<>,.;:!~%&'\"":
                result.append(" ")
    return re.sub(r"\s+", " ", "".join(result)).strip()


def _alternate_operators(latex):
    value = re.sub(r"\\sum\b", "\x00p\x00", str(latex))
    value = re.sub(r"\\prod\b", "\x00z\x00", value)
    value = re.sub(r"\\int\b", "\x00r\x00", value)
    value = re.sub(r"\\oint\b", "\x00r\x00", value)
    return "".join(normalize_latex(value.replace("\x00", " ")).split())


def _contains_multiset(container, required):
    available, needed = Counter(container), Counter(required)
    return all(available[key] >= count for key, count in needed.items())


def _fuzzy_ratio(target, source):
    size = len(target)
    low, high = max(4, int(size * .75)), int(size * 1.35) + 4
    best = 0.0
    for window_size in range(low, min(high, len(source)) + 1):
        for start in range(0, len(source) - window_size + 1):
            window = source[start:start + window_size]
            if abs(len(window) - size) <= 12:
                best = max(best, SequenceMatcher(None, target, window).ratio())
                if best > .97:
                    return round(best, 2)
    return round(best, 2)


# Localization deliberately folds symbols. Confirmation must compare the
# entire visible expression, including case, decimal points and operators.
_EVIDENCE_COMMANDS = {
    'le': '≤', 'leq': '≤', 'ge': '≥', 'geq': '≥', 'ne': '≠', 'neq': '≠',
    'times': '×', 'cdot': '·', 'pm': '±', 'mp': '∓', 'approx': '≈',
    'ldots': '...', 'dots': '...', 'cdots': '⋯', 'infty': '∞',
    'left': '', 'right': '', 'quad': '', 'qquad': '',
}


def _same_visible_symbols(words, latex):
    def compact(value):
        return ''.join(value.split()).replace('−', '-').replace('…', '...')

    # Leave unsupported commands literal rather than guessing their meaning.
    candidate = re.sub(r'\\([A-Za-z]+)',
                       lambda m: _EVIDENCE_COMMANDS.get(m[1], m[0]), str(latex))
    candidate = re.sub(r'\\[,;:! ]', '', candidate)
    candidate = candidate.translate(str.maketrans('', '', '{}_^'))
    return compact(''.join(map(str, words))) == compact(candidate)


def match_latex(words, latex):
    """Return source-text evidence without treating similarity as correctness."""
    normalized_latex = "".join(normalize_latex(latex).split())
    originals = list(words)
    words = [normalize_word(word) for word in originals]
    words = [word for word in words if word]
    if not normalized_latex:
        return {"score": None, "method": "empty-latex"}
    source = "".join(words)
    if not source:
        return {"score": 0.0, "method": "no-text"}
    if normalized_latex in source:
        if _same_visible_symbols(originals, latex):
            return {"score": 1.0, "method": "exact-subseq"}
        return {"score": 0.0, "method": "symbol-mismatch"}
    if "sum" in normalized_latex:
        alternate = _alternate_operators(latex)
        if alternate and alternate in source:
            return {"score": 1.0, "method": "alt-ops"}
    if (len(normalized_latex) <= 4 and len(source) <= len(normalized_latex) + 3
            and _contains_multiset(source, normalized_latex)):
        return {"score": 1.0, "method": "multiset"}
    ratio = _fuzzy_ratio(normalized_latex, source)
    return {"score": round(ratio, 2), "method": "fuzzy"}
