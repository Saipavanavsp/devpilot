"""Splitting source code and questions into search terms."""

import re

WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
MAX_TERMS = 4_000
STOP_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "then",
        "there",
        "this",
        "to",
        "was",
        "we",
        "when",
        "where",
        "which",
        "will",
        "with",
        "you",
        "your",
        "should",
        "must",
        "not",
        "def",
        "self",
        "return",
        "import",
        "none",
        "true",
        "false",
    ]
)


def search_terms(text: str) -> list[str]:
    """Lower-case terms; identifiers are kept whole and also split into their words."""
    terms: list[str] = []
    for word in WORD.findall(text):
        whole = word.lower().strip("_")
        if not whole:
            continue
        parts = [part.lower() for piece in word.split("_") for part in CAMEL.findall(piece)]
        if len(parts) > 1 and len(whole) <= 60:
            terms.append("".join(parts))
        terms += [p for p in parts if p not in STOP_WORDS and 1 < len(p) <= 60]
        if len(terms) >= MAX_TERMS:
            break
    return terms[:MAX_TERMS]


def search_text(*parts: str) -> str:
    return " ".join(search_terms(" ".join(parts)))


def estimate_tokens(text: str) -> int:
    return len(text) // 4 + 1
