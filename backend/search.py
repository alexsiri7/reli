"""Search by meaning (#1948): the Things a free-text query is about, most relevant first.

The Things a search covers come from :func:`backend.queries.search_scope`. Each is scored by
meaning — the cosine of its embedding and the query's — and by words, the share of the query's
english lexemes its text holds. Without the embedding service the score is the words alone, and the
answer says so.

A Thing is embedded by the first search that covers it, and again only when the text sent changes,
so saving never waits on the embedding service and existing Things are embedded in batches by the
search that first needs them. The vectors live in ``search_embeddings``: search bookkeeping derived
from the graph, not graph state, so it is not journalled.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, NamedTuple

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, REAL, UUID
from sqlmodel import Session

from . import embeddings, queries
from .db_models import ThingRecord

MAX_SEARCH_LIMIT = 50


class Found(NamedTuple):
    """A Thing a search returned, with its relevance from 0 to 1."""

    thing: ThingRecord
    score: float


class SearchResult(NamedTuple):
    """What a search found, and whether meaning was used or the words alone decided."""

    found: list[Found]
    by_meaning: bool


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


def _sent(search: str) -> str:
    return search[: embeddings.MAX_INPUT_CHARS]


def _digest(sent: str) -> str:
    """Names the model as well as the text, so a model change re-embeds rather than mixing spaces."""
    return hashlib.sha256(f"{embeddings.EMBEDDING_MODEL}\n{sent}".encode()).hexdigest()


def _lexemes(session: Session, texts: Sequence[str]) -> list[frozenset[str]]:
    rows = session.connection().execute(_LEXEMES, {"texts": list(texts)}).scalars().all()
    return [frozenset(row) for row in rows]


def _vectors(
    session: Session, query: str, things: Sequence[ThingRecord], texts: Sequence[str]
) -> tuple[list[float], dict[uuid.UUID, list[float]]] | None:
    """The query's vector and every Thing's with text, embedding what is missing or out of date.

    Each batch is stored and committed before the next is sent, so a failure part-way keeps what
    was already embedded and the next search carries on from there. ``None`` when the embedding
    service gave nothing usable, so the caller falls back to words for the whole answer.
    """
    stored = {
        row.thing_id: (row.digest, list(row.embedding))
        for row in session.connection().execute(_STORED, {"ids": [thing.id for thing in things]})
    }

    vectors: dict[uuid.UUID, list[float]] = {}
    pending: list[tuple[uuid.UUID, str, str]] = []
    for thing, search in zip(things, texts, strict=True):
        sent = _sent(search)
        if not sent.strip():
            continue
        digest = _digest(sent)
        if thing.id in stored and stored[thing.id][0] == digest:
            vectors[thing.id] = stored[thing.id][1]
        else:
            pending.append((thing.id, digest, sent))

    sents = [_sent(query), *(sent for _, _, sent in pending)]
    query_vector: list[float] = []
    try:
        for start in range(0, len(sents), embeddings.BATCH_SIZE):
            got = embeddings.embed(sents[start : start + embeddings.BATCH_SIZE])
            if start == 0:
                query_vector, *got = got
            batch = pending[max(start - 1, 0) : start + embeddings.BATCH_SIZE - 1]
            _store(session, batch, got)
            vectors.update(zip((thing_id for thing_id, _, _ in batch), got, strict=True))
    except embeddings.EmbeddingUnavailable:
        return None

    return query_vector, vectors


def _store(session: Session, batch: Sequence[tuple[uuid.UUID, str, str]], vectors: Sequence[list[float]]) -> None:
    if not batch:
        return
    now = datetime.now(UTC)
    session.connection().execute(
        _STORE,
        [
            {"thing_id": thing_id, "digest": digest, "embedding": vector, "embedded_at": now}
            for (thing_id, digest, _), vector in zip(batch, vectors, strict=True)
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
        return SearchResult(found=[], by_meaning=False)

    texts = [search_text(thing) for thing in things]
    # Read before anything is committed: a commit expires every loaded Thing.
    order = {thing.id: (-thing.priority, thing.title) for thing in things}
    query_lexemes, *thing_lexemes = _lexemes(session, [query, *texts])
    meaning = _vectors(session, query, things, texts)

    found = []
    for thing, lexemes in zip(things, thing_lexemes, strict=True):
        score = len(query_lexemes & lexemes) / len(query_lexemes) if query_lexemes else 0.0
        if meaning is not None:
            query_vector, vectors = meaning
            vector = vectors.get(thing.id)
            cosine = sum(q * v for q, v in zip(query_vector, vector, strict=True)) if vector else 0.0
            score = (max(cosine, 0.0) + score) / 2
        if score > 0:
            found.append(Found(thing=thing, score=round(score, 4)))

    found.sort(key=lambda f: (-f.score, *order[f.thing.id]))
    return SearchResult(found=found[:limit], by_meaning=meaning is not None)
