"""entity_resolver.py - fuzzy party/product matching with ambiguity awareness."""
from __future__ import annotations

import difflib
import re
from typing import Iterable

try:
    from rapidfuzz import fuzz
except Exception:
    fuzz = None

_CORP_STOP = {
    "pvt", "private", "ltd", "limited", "llp", "co", "company",
    "m/s", "ms", "the", "inc", "corp", "corporation",
}
_WORD_RE = re.compile(r"[a-z0-9]+")


def clean_name_tokens(name: str) -> list[str]:
    toks = _WORD_RE.findall(str(name or "").lower())
    return [t for t in toks if t not in _CORP_STOP]


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return max(0.86, min(len(a), len(b)) / max(len(a), len(b)))
    if fuzz is not None:
        return float(fuzz.WRatio(a, b)) / 100.0
    return float(difflib.SequenceMatcher(None, a, b).ratio())


def resolve_candidates(
    content_tokens: Iterable[str],
    id_to_name: dict[str, str],
    min_score: float = 0.80,
    ambiguity_delta: float = 0.06,
) -> tuple[list[tuple[str, float]], list[tuple[str, str, float]]]:
    """Return (winners, close_alternatives).

    close_alternatives contains [(id, name, score), ...] when near-ties exist
    so callers can surface ambiguity instead of silently guessing.
    """
    q_toks = [t.strip().lower() for t in content_tokens if t and len(t.strip()) >= 2]
    if not q_toks or not id_to_name:
        return [], []

    scored: list[tuple[str, str, float]] = []
    q_joined = " ".join(q_toks)
    for eid, disp in id_to_name.items():
        nt = clean_name_tokens(disp)
        if not nt:
            continue
        hits = 0
        total_sim = 0.0
        for qt in q_toks:
            best = max((_sim(qt, w) for w in nt), default=0.0)
            if best >= min_score:
                hits += 1
                total_sim += best
        phrase_sim = _sim(q_joined, " ".join(nt))
        if hits == 0 and phrase_sim < 0.85:
            continue
        coverage = hits / max(len(nt), 1)
        score = total_sim + coverage + (0.25 * phrase_sim if phrase_sim >= 0.85 else 0.0)
        scored.append((str(eid), str(disp), round(score, 4)))

    if not scored:
        return [], []
    scored.sort(key=lambda x: -x[2])
    best_score = scored[0][2]
    winners = [(eid, sc) for eid, _, sc in scored if sc >= best_score - 0.05]
    close_alts = [
        (eid, disp, sc)
        for eid, disp, sc in scored[len(winners):]
        if best_score - sc <= ambiguity_delta
    ]
    return winners, close_alts
