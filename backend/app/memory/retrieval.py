"""Rank current facts and their source excerpts as a single evidence unit."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from typing import Literal

from .embedding import EmbeddingAdapter
from .ledger import Record

logger = logging.getLogger(__name__)
Mode = Literal["recent", "lexical", "vector", "hybrid"]


def terms(text: str) -> set[str]:
    tokens = set()
    for word in re.findall(
        r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+",
        unicodedata.normalize("NFKC", text).casefold(),
    ):
        if word.isascii() or len(word) < 2:
            tokens.add(word)
        else:
            tokens.update(word[i : i + 2] for i in range(len(word) - 1))
    return tokens


def _lexical(query, documents):
    q = terms(query)
    corpus = [terms(doc) for doc in documents]
    frequency = Counter(t for doc in corpus for t in doc)

    def score(doc):
        return sum(
            (2 if t.isascii() else 1) * math.log1p(len(corpus) / frequency[t])
            for t in sorted(doc & q)
        )

    return [score(doc) for doc in corpus]


def _cosine(left, right):
    denom = math.hypot(*left) * math.hypot(*right)
    if not math.isfinite(denom) or not denom or len(left) != len(right):
        raise ValueError("Bad embedding")
    return math.sumprod(left, right) / denom


def _rank(scores, minimum):
    # Equal scores get the same vote. Do not encode recency in each modality.
    ranks = {}
    previous = None
    for pos, index in enumerate(
        sorted(range(len(scores)), key=scores.__getitem__, reverse=True), 1
    ):
        value = scores[index]
        if value <= minimum:
            break
        if previous != value:
            rank = pos
            previous = value
        ranks[index] = rank
    return ranks


class Retrieval:
    """Use the configured embedding backend only if explicitly provided."""

    def __init__(
        self, embedding: EmbeddingAdapter | None = None, *, minimum: float | None = None
    ):
        self.embedding = embedding
        self.minimum = minimum or 0.0
        self._cache = {}
        self._lock = asyncio.Lock()

    async def _vectors(self, query, docs):
        adapter = self.embedding
        if adapter is None:
            raise ValueError("Embedding disabled")
        async with self._lock:
            missing = tuple(d for d in dict.fromkeys(docs) if d not in self._cache)
            if missing:
                vectors = await adapter.embed_documents(missing)
                self._cache.update(zip(missing, vectors, strict=True))
            selected = [self._cache[d] for d in docs]
            # Keep only the active bounded candidate pool.
            self._cache = dict(zip(docs, selected, strict=True))
        q = await adapter.embed_query(query)
        return [_cosine(v, q) for v in selected]

    async def select(
        self,
        records: Sequence[Record],
        query: str,
        *,
        limit: int = 6,
        mode: Mode = "hybrid",
        strict: bool = False,
    ) -> tuple[Record, ...]:
        if not query.strip() or limit < 1 or not records:
            return ()
        if mode == "recent":
            return tuple(records[:limit])
        # Preselect with a cheap lexical scan before optional network embedding.
        query = query[:2048]
        docs = [f"{r.fact.topic} {r.fact.key} {r.fact.value}" for r in records]
        quotes = [r.fact.quote for r in records]
        lexical = [
            max(a, b)
            for a, b in zip(_lexical(query, docs), _lexical(query, quotes), strict=True)
        ]
        pool = sorted(range(len(records)), key=lexical.__getitem__, reverse=True)[:64]
        votes = []
        if mode != "vector":
            votes.append(_rank([lexical[i] for i in pool], 0))
        if mode != "lexical" and (self.embedding is not None or mode == "vector"):
            try:
                async with asyncio.timeout(4):
                    values = await self._vectors(
                        query, [docs[i] for i in pool] + [quotes[i] for i in pool]
                    )
                # MaxSim across a fact and its excerpt. Each parent votes once.
                votes.append(
                    _rank(
                        [
                            max(values[j], values[j + len(pool)])
                            for j in range(len(pool))
                        ],
                        self.minimum,
                    )
                )
            except Exception:
                if strict or mode == "vector":
                    raise
                logger.warning("Falling back to lexical recall", exc_info=True)
        scores = Counter()
        for ranks in votes:
            for j, rank in ranks.items():
                scores[pool[j]] += 1 / (60 + rank)
        best = sorted(
            scores,
            key=lambda i: (scores[i], lexical[i], records[i].version),
            reverse=True,
        )
        return tuple(records[i] for i in best[:limit])
