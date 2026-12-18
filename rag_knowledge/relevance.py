"""Lexical relevance scoring (BM25) for the local prototype knowledge base.

BM25 is always computed and acts as the lexical backbone and relevance gate of
hybrid retrieval; when the store was built with a semantic embedding model
(e.g. ``bge-m3``), :mod:`rag_knowledge.qa` fuses semantic hits into this ranking
with reciprocal-rank fusion. The score itself is deterministic and depends only
on term overlap (same tokenizer as the hash embeddings).
"""

from __future__ import annotations

from collections import Counter
import math
from typing import Sequence

from rag_knowledge.embeddings import _tokens

#: BM25 term-frequency saturation and length-normalisation parameters.
BM25_K1 = 1.5
BM25_B = 0.75


def tokenize(text: str) -> list[str]:
    """Tokenize text exactly like the hash embedding does (ASCII words + CJK bigrams)."""

    return _tokens(text or "")


class BM25Index:
    """In-memory BM25 index over a small, fixed corpus of chunk texts."""

    def __init__(
        self,
        texts: Sequence[str],
        *,
        k1: float = BM25_K1,
        b: float = BM25_B,
    ) -> None:
        self._k1 = k1
        self._b = b
        self._tokens: list[list[str]] = [tokenize(text) for text in texts]
        self._count = len(self._tokens)
        lengths = [len(tokens) for tokens in self._tokens]
        self._avgdl = (sum(lengths) / self._count) if self._count else 0.0

        document_freq: Counter[str] = Counter()
        for tokens in self._tokens:
            document_freq.update(set(tokens))
        self._idf: dict[str, float] = {
            term: math.log(1 + (self._count - freq + 0.5) / (freq + 0.5))
            for term, freq in document_freq.items()
        }

    @property
    def size(self) -> int:
        return self._count

    def score(self, query: str, position: int) -> float:
        """BM25 score of one indexed text against ``query`` (0.0 when no term overlaps)."""

        tokens = self._tokens[position]
        if not tokens:
            return 0.0
        term_freq = Counter(tokens)
        length = len(tokens)
        normaliser = self._k1 * (1 - self._b + self._b * length / self._avgdl)
        total = 0.0
        for term in tokenize(query):
            freq = term_freq.get(term)
            if not freq:
                continue
            idf = self._idf.get(term, 0.0)
            total += idf * (freq * (self._k1 + 1)) / (freq + normaliser)
        return total

    def rank(
        self,
        query: str,
        *,
        top_k: int | None = None,
        min_score: float = 0.0,
    ) -> list[tuple[int, float]]:
        """Rank indexed texts by descending BM25 score.

        Only texts with ``score > min_score`` are returned, so a query that shares
        no term with the corpus (e.g. ``你好``) yields an empty list instead of
        arbitrary noise matches.
        """

        scored = [
            (position, self.score(query, position)) for position in range(self._count)
        ]
        matched = [(position, value) for position, value in scored if value > min_score]
        matched.sort(key=lambda item: item[1], reverse=True)
        if top_k is not None:
            matched = matched[: max(0, top_k)]
        return matched
