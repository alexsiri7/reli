"""Search by meaning (#1948): the Things a free-text query is about, most relevant first.

The Things a search covers come from :func:`backend.queries.search_scope`. Each is scored by
meaning — the cosine of its embedding and the query's — and by words, the share of the query's
english lexemes its text holds. Without the embedding service the score is the words alone, and the
answer says so. A text the service refuses is set aside until it changes or the process restarts;
every other Thing keeps its meaning and the answer counts how many were matched by words alone.

A Thing is embedded by the first search that covers it, and again only when the text sent changes,
so saving never waits on the embedding service and existing Things are embedded in batches by the
search that first needs them. The vectors live in ``search_embeddings``: search bookkeeping derived
from the graph, not graph state, so it is not journalled.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal, NamedTuple

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, REAL, UUID
from sqlmodel import Session

from . import embeddings, queries
from .db_models import ThingRecord
from .search_ranking import Candidate, PendingEmbedding, plan_embeddings, rank, truncate_text

logger = logging.getLogger(__name__)

MAX_SEARCH_LIMIT = 50


class Found(NamedTuple):
    """A Thing a search returned, with its relevance from 0 to 1."""

    thing: ThingRecord
    score: float


class SearchResult(NamedTuple):
    """What a search found, whether meaning was used, and how many Things were matched by words alone."""

    found: list[Found]
    by_meaning: bool
    words_only: int


_LEXEMES = text(
    """
    SELECT tsvector_to_array(to_tsvector('english', t))
    FROM unnest(:texts) WITH ORDINALITY AS u(t, ord)
    ORDER BY ord
    """
).bindparams(bindparam("texts", type_=ARRAY(Text)))

_STORED = text("SELECT thing_id, digest, embedding FROM search_embeddings WHERE thing_id = ANY(:ids)").bindparams(
    bindparam("ids", type_=ARRAY(UUID(as_uuid=True)))
)

_STORE = text(
    """
    INSERT INTO search_embeddings (thing_id, digest, embedding, embedded_at)
    VALUES (:thing_id, :digest, :embedding, :embedded_at)
    ON CONFLICT (thing_id) DO UPDATE
    SET digest = excluded.digest, embedding = excluded.embedding, embedded_at = excluded.embedded_at
    """
).bindparams(bindparam("embedding", type_=ARRAY(REAL)))


def search_text(thing: ThingRecord) -> str:
    """The text a Thing is searched by: its title, description and notes, in note-key order."""
    parts = [thing.title, *([thing.description] if thing.description else [])]
    parts.extend(thing.notes[key] for key in sorted(thing.notes))
    return "\n\n".join(parts)


def _lexemes(session: Session, texts: Sequence[str]) -> list[frozenset[str]]:
    rows = session.connection().execute(_LEXEMES, {"texts": list(texts)}).scalars().all()
    return [frozenset(row) for row in rows]


# Digests of texts the service refused, held for the life of the process so a restart or an edit
# retries them.
_refused: set[str] = set()


def _embed_batch(session: Session, batch: Sequence[PendingEmbedding]) -> dict[uuid.UUID, list[float]]:
    try:
        got = embeddings.embed([item.text for item in batch])
    except embeddings.EmbeddingRefused:
        if len(batch) == 1:
            _refused.add(batch[0].digest)
            logger.warning("embedding service refused Thing %s; matching by words only", batch[0].thing_id)
            return {}
        half = len(batch) // 2
        return _embed_batch(session, batch[:half]) | _embed_batch(session, batch[half:])
    _store(session, batch, got)
    return dict(zip((item.thing_id for item in batch), got, strict=True))


def _vectors(
    session: Session, query: str, texts: Mapping[uuid.UUID, str]
) -> tuple[list[float], dict[uuid.UUID, list[float]]] | None:
    """The query's vector and every Thing's with text, embedding what is missing or out of date.

    Each batch is stored and committed before the next is sent, so a failure part-way keeps what
    was already embedded and the next search carries on from there. A refused batch is split in half
    until each refused text stands alone, its digest is held in ``_refused``, and the rest are
    embedded normally. ``None`` when the embedding service gave nothing usable or no Thing in scope
    has a vector, so the caller falls back to words for the whole answer.
    """
    stored = {
        row.thing_id: (row.digest, list(row.embedding))
        for row in session.connection().execute(_STORED, {"ids": list(texts)})
    }
    plan = plan_embeddings(
        texts,
        stored_digests={thing_id: digest for thing_id, (digest, _) in stored.items()},
        model=embeddings.EMBEDDING_MODEL,
        max_bytes=embeddings.MAX_INPUT_BYTES,
    )
    vectors = {thing_id: stored[thing_id][1] for thing_id in plan.reusable}
    pending = [item for item in plan.pending if item.digest not in _refused]
    if not vectors and not pending:
        return None

    try:
        [query_vector] = embeddings.embed([truncate_text(query, embeddings.MAX_INPUT_BYTES)])
        for start in range(0, len(pending), embeddings.BATCH_SIZE):
            vectors |= _embed_batch(session, pending[start : start + embeddings.BATCH_SIZE])
    except embeddings.EmbeddingUnavailable:
        return None

    return (query_vector, vectors) if vectors else None


def _store(session: Session, batch: Sequence[PendingEmbedding], vectors: Sequence[list[float]]) -> None:
    now = datetime.now(UTC)
    session.connection().execute(
        _STORE,
        [
            {"thing_id": item.thing_id, "digest": item.digest, "embedding": vector, "embedded_at": now}
            for item, vector in zip(batch, vectors, strict=True)
        ],
    )
    session.commit()


def search_things(
    session: Session,
    *,
    query: str,
    tags: Sequence[str] | None = None,
    match: Literal["any", "all"] = "any",
    active: bool | None = True,
    limit: int = 10,
) -> SearchResult:
    """The Things in scope that *query* is about, most relevant first, at most *limit* of them.

    With meaning, the score is the mean of the cosine similarity (floored at 0) and the word score;
    without it, the word score alone. A Thing scoring 0 is left out. There is no threshold beyond
    that: what counts as related is the session's judgement, not Reli's.

    Raises:
        ValueError: *query* is blank.
    """
    if not query.strip():
        raise ValueError("query is blank")

    things = queries.search_scope(session, tags=tags, match=match, active=active)
    if not things:
        return SearchResult(found=[], by_meaning=False, words_only=0)

    # Read before _vectors commits: a commit expires every loaded Thing.
    texts = {thing.id: search_text(thing) for thing in things}
    query_lexemes, *thing_lexemes = _lexemes(session, [query, *texts.values()])
    candidates = [
        Candidate(thing_id=thing.id, priority=thing.priority, title=thing.title, lexemes=lexemes)
        for thing, lexemes in zip(things, thing_lexemes, strict=True)
    ]

    meaning = _vectors(session, query, texts)
    query_vector, vectors = meaning if meaning is not None else (None, {})
    candidates = [c._replace(vector=vectors.get(c.thing_id)) for c in candidates]
    ranked = rank(candidates, query_lexemes=query_lexemes, query_vector=query_vector, limit=limit)

    # get_one reloads rows expired by a batch commit; model_dump reads __dict__ without unexpiring.
    return SearchResult(
        found=[Found(thing=session.get_one(ThingRecord, item.thing_id), score=item.score) for item in ranked],
        by_meaning=meaning is not None,
        words_only=len(things) - len(vectors),
    )
