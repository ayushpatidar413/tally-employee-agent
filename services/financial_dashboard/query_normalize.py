"""query_normalize.py - clean query text, map Hinglish/accounting terms, and fix typos."""
from __future__ import annotations

import difflib
import re

try:
    from rapidfuzz import fuzz, process
except Exception:
    fuzz = None
    process = None

try:
    from services.query_spellcheck import BUSINESS_WORDS, HINGLISH_WORDS
except Exception:
    BUSINESS_WORDS = set()
    HINGLISH_WORDS = set()

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-/][a-z0-9]+)*")

_ALIASES: dict[str, str] = {
    "pyable": "payable",
    "payble": "payable",
    "paybles": "payables",
    "recievable": "receivable",
    "receivble": "receivable",
    "recivables": "receivables",
    "unsettld": "unsettled",
    "unsettle": "unsettled",
    "bakaya": "pending",
    "bakaaya": "pending",
    "bakiya": "pending",
    "khrid": "purchase",
    "khrida": "purchase",
    "khride": "purchase",
    "khridi": "purchase",
    "bikri": "sales",
    "prodct": "product",
    "prodcts": "products",
    "itmes": "items",
    "itm": "item",
    "invocie": "invoice",
    "invoce": "invoice",
    "reciept": "receipt",
    "reciepts": "receipts",
    "paymnt": "payment",
    "paymnts": "payments",
    "amout": "amount",
    "amnt": "amount",
    "quantty": "quantity",
    "qnty": "quantity",
    "compair": "compare",
    "mothly": "monthly",
    "mnthly": "monthly",
}


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(str(text or "").lower())


def _best_vocab_match(tok: str, vocab: list[str], cutoff: float = 0.83) -> str | None:
    if process is not None and fuzz is not None and vocab:
        hit = process.extractOne(tok, vocab, scorer=fuzz.ratio, score_cutoff=cutoff * 100.0)
        return hit[0] if hit else None
    hits = difflib.get_close_matches(tok, vocab, n=1, cutoff=cutoff)
    return hits[0] if hits else None


def normalize_tokens(
    tokens: list[str],
    vocab: list[str],
    protected: set[str] | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Return (normalized_tokens, [(original, corrected), ...])."""
    keep = protected or set()
    known = set(vocab) | keep | set(BUSINESS_WORDS) | set(HINGLISH_WORDS)
    out: list[str] = []
    fixes: list[tuple[str, str]] = []
    for tok in tokens:
        if tok in _ALIASES:
            mapped = _ALIASES[tok]
            if mapped != tok:
                fixes.append((tok, mapped))
            out.append(mapped)
            continue
        if tok in known or tok.isdigit() or len(tok) < 4:
            out.append(tok)
            continue
        match = _best_vocab_match(tok, vocab, cutoff=0.83)
        if match and match != tok:
            fixes.append((tok, match))
            out.append(match)
        else:
            out.append(tok)
    return out, fixes
