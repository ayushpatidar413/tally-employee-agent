"""answer_composer.py - consistent formatting and helpful fallback composition."""
from __future__ import annotations

from typing import Any

NL = chr(10)


def enrich_basis(
    base_basis: str,
    sources_info: dict[str, Any] | None = None,
    typo_fixes: list[tuple[str, str]] | None = None,
) -> str:
    parts = [p.strip() for p in (base_basis or "").split("|") if p.strip()]
    if sources_info and sources_info.get("count", 0) > 0:
        cnt = sources_info["count"]
        sample = ", ".join(sources_info.get("names", [])[:3])
        parts.append(f"sources={cnt} ({sample})" if sample else f"sources={cnt}")
    if typo_fixes:
        mapped = ", ".join(f"{a}->{b}" for a, b in typo_fixes[:4])
        parts.append(f"typo_mapped={mapped}")
    return " | ".join(parts)


def compose_payload(
    headline: str,
    bullets: list[str],
    table: list[dict[str, Any]],
    operation: str,
    basis: str,
    confidence: str = "High",
) -> dict[str, Any]:
    lines = [headline] + [b for b in (bullets or []) if b] + [f"Basis: {basis} | Confidence: {confidence}"]
    return {
        "answer": NL.join(lines),
        "operation": operation,
        "table": table or [],
    }
