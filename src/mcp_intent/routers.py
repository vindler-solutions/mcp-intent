"""Routers pick the guidance family for an agent's stated task.

Any object with an async `route(task, guidance) -> str | None` works. `KeywordRouter` ships with
the package and needs nothing else. For a model-based router see `mcp_intent.anthropic_router`
(install `mcp-intent[anthropic]`); the benchmark used that one.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Sequence
from typing import Protocol

from .guidance import Guidance

_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "i",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "please",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "with",
        "you",
        "your",
    ]
)
KEYWORD_WEIGHT = 3  # a configured keyword counts for more than a word shared with `when`


MAX_FAMILIES = 3  # most families one stated task is routed to


class Router(Protocol):
    """Returns the family, or the families in the order the task asks for them, or None."""

    async def route(self, task: str, guidance: Guidance) -> str | Sequence[str] | None: ...


def parse_families(answer: str, names: Collection[str]) -> list[str]:
    """Families named in a model's comma-separated answer: known names only, first mention kept,
    at most MAX_FAMILIES. "none" or anything unknown gives an empty list."""
    picked: list[str] = []
    for part in answer.lower().replace("\n", ",").split(","):
        name = part.strip().strip(".:'\"`")
        if name in names and name not in picked:
            picked.append(name)
    return picked[:MAX_FAMILIES]


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOPWORDS}


class KeywordRouter:
    """Scores each family by its configured keywords (phrases found in the task text) and by the
    words the task shares with the family's name and `when`, each word weighted by how few
    families use it, so words every family shares ("order", "customer") count for little.
    Returns None when nothing scores, so the caller falls back. Deterministic and free; give each
    family a few keywords, since descriptions alone route loosely worded tasks poorly."""

    async def route(self, task: str, guidance: Guidance) -> str | None:
        text = task.lower()
        task_words = _words(task)
        vocab = {
            name: _words(f.when) | _words(name.replace("_", " "))
            for name, f in guidance.families.items()
        }
        count: dict[str, int] = {}
        for words in vocab.values():
            for w in words:
                count[w] = count.get(w, 0) + 1
        n = len(vocab)
        best, best_score = None, 0.0
        for name, family in guidance.families.items():
            score: float = KEYWORD_WEIGHT * sum(1 for k in family.keywords if k in text)
            score += sum(math.log((n + 1) / count[w]) for w in task_words & vocab[name])
            if score > best_score:
                best, best_score = name, score
        return best
