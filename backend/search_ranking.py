"""Pure search ranking and re-embedding rules, with no database or network I/O (#1963).

Nothing here touches a session, HTTP client, settings or embedding client: :mod:`backend.search`
reads the Things, lexemes and stored embeddings, calls these functions, and keeps the SQL,
batching, commits, fallback and mapping ids back to ``ThingRecord``.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import NamedTuple


class Candidate(NamedTuple):
    """Plain values needed to score and order one Thing without touching the ORM."""

    thing_id: uuid.UUID
    priority: float
    title: str
    lexemes: AbstractSet[str]
    vector: Sequence[float] | None = None


class Ranked(NamedTuple):
    """A candidate's id and its rounded relevance score."""

    thing_id: uuid.UUID
    score: float


class PendingEmbedding(NamedTuple):
    """A Thing whose embedding is missing or out of date and needs to be sent to the model."""

    thing_id: uuid.UUID
    digest: str
    text: str


class EmbeddingPlan(NamedTuple):
    """Which stored embeddings can be reused and which texts must be embedded."""

    reusable: list[uuid.UUID]
    pending: list[PendingEmbedding]


def truncate_text(text: str, max_bytes: int) -> str:
    """Cut *text* to at most *max_bytes* UTF-8 bytes, dropping any split trailing character."""
    return text.encode()[:max_bytes].decode(errors="ignore")


def text_digest(model: str, sent: str) -> str:
    """Names the model as well as the text, so a model change re-embeds rather than mixing spaces."""
    return hashlib.sha256(f"{model}\n{sent}".encode()).hexdigest()


def plan_embeddings(
    texts: Mapping[uuid.UUID, str],
    stored_digests: Mapping[uuid.UUID, str],
    *,
    model: str,
    max_bytes: int,
) -> EmbeddingPlan:
    """Split *texts* into Things whose stored embedding still matches and Things to embed.

    Blank texts (after truncation to *max_bytes*) are skipped: they are neither reused nor sent.
    """
    reusable: list[uuid.UUID] = []
    pending: list[PendingEmbedding] = []
    for thing_id, text in texts.items():
        sent = truncate_text(text, max_bytes)
        if not sent.strip():
            continue
        digest = text_digest(model, sent)
        if stored_digests.get(thing_id) == digest:
            reusable.append(thing_id)
        else:
            pending.append(PendingEmbedding(thing_id=thing_id, digest=digest, text=sent))
    return EmbeddingPlan(reusable=reusable, pending=pending)


def word_score(query_lexemes: AbstractSet[str], lexemes: AbstractSet[str]) -> float:
    """Share of *query_lexemes* that appear in *lexemes*, or 0 when the query has none."""
    return len(query_lexemes & lexemes) / len(query_lexemes) if query_lexemes else 0.0


def relevance(words: float, cosine: float | None) -> float:
    """Combined relevance score; *cosine* is ``None`` when searching by words alone."""
    if cosine is None:
        return words
    return (max(cosine, 0.0) + words) / 2


def rank(
    candidates: Iterable[Candidate],
    *,
    query_lexemes: AbstractSet[str],
    query_vector: Sequence[float] | None = None,
    limit: int,
) -> list[Ranked]:
    """Score, filter, round, order and limit *candidates* for one query.

    Candidates with an unrounded score of 0 are dropped. Survivors are rounded to four decimal
    places and ordered by rounded score descending, priority descending, then title ascending.
    """
    scored: list[tuple[Ranked, float, str]] = []
    for candidate in candidates:
        words = word_score(query_lexemes, candidate.lexemes)
        if query_vector is None:
            cosine: float | None = None
        elif candidate.vector:
            cosine = sum(q * v for q, v in zip(query_vector, candidate.vector, strict=True))
        else:
            cosine = 0.0
        score = relevance(words, cosine)
        if score > 0:
            scored.append(
                (
                    Ranked(thing_id=candidate.thing_id, score=round(score, 4)),
                    candidate.priority,
                    candidate.title,
                )
            )

    scored.sort(key=lambda item: (-item[0].score, -item[1], item[2]))
    return [item[0] for item in scored[:limit]]
