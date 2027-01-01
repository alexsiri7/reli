"""The only write path into the graph.

Every public function here writes its row and its journal entry in a single transaction, so there
is no way to change a Thing or a relationship without leaving a record of the change. Nothing
outside this module may construct or mutate ``ThingRecord`` / ``RelationshipRecord``;
``backend/tests/test_architecture.py`` enforces that.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from .db_models import (
    PREFERENCE_TAG,
    REJECTED_TAG,
    USER_ANCHOR_ID,
    USER_TAG,
    Actor,
    EntityType,
    JournalRecord,
    Operation,
    RelationshipRecord,
    RelationshipType,
    ThingRecord,
)
from .thing_rules import (
    BACKFILL_PER_DAY,
    HEARTBEAT_MAX_DAYS_AHEAD,
    MAX_CONTEXT_CHARS,
    MAX_DESCRIPTION_CHARS,
    MAX_MAPPING_BYTES,
    MAX_SCOPE_CHARS,
    MAX_TAG_CHARS,
    MAX_TAGS,
    MAX_TITLE_CHARS,
    FieldTooLarge,
    HeartbeatProtected,
    InvalidEdge,
    PreferenceNotRecordable,
    Refused,
    RejectionProtected,
    backfill_defaults,
    capture_defaults,
    check_edge_shape,
    check_evidence_source,
    check_evidence_source_kept,
    check_heartbeat_kept,
    check_rejection_edge_kept,
    check_rejection_kept,
    check_text,
    check_thing_fields,
    is_followed_up,
    normalise_preference,
)

__all__ = [
    "BACKFILL_PER_DAY",
    "HEARTBEAT_MAX_DAYS_AHEAD",
    "MAX_CONTEXT_CHARS",
    "MAX_DESCRIPTION_CHARS",
    "MAX_MAPPING_BYTES",
    "MAX_SCOPE_CHARS",
    "MAX_TAGS",
    "MAX_TAG_CHARS",
    "MAX_TITLE_CHARS",
    "Actor",
    "DuplicateRelationship",
    "EntityType",
    "FieldTooLarge",
    "HeartbeatProtected",
    "InvalidEdge",
    "NotAPreference",
    "Operation",
    "PreferenceNotRecordable",
    "Refused",
    "RejectionProtected",
    "StaleWrite",
    "ThingNotFound",
    "add_preference_evidence",
    "backfill_checkin_dates",
    "collapse_duplicate_evidence",
    "create_thing",
    "get_or_create_user_anchor",
    "record_preference",
    "reject_preference",
    "relate",
    "unrelate",
    "update_thing",
]


class ThingNotFound(LookupError):
    """Raised when a mutation names a Thing or relationship that does not exist."""


class StaleWrite(Refused):
    """Raised by :func:`update_thing` when ``expected_updated_at`` no longer matches the Thing."""


class DuplicateRelationship(Refused):
    """Raised by :func:`relate` when the database refuses a second edge the pair already carries.

    Only ``EvidenceFor`` is constrained that way (see :func:`relate`). ``existing`` is the edge
    that stands, so the caller can point at it rather than guess.
    """

    def __init__(self, existing: RelationshipRecord) -> None:
        self.existing = existing
        message = (
            f"an {existing.relationship_type.value} edge from {existing.source_thing_id} to "
            f"{existing.target_thing_id} already exists ({existing.id})"
        )
        if existing.relationship_type is RelationshipType.EVIDENCE_FOR:
            message += "; add_preference_evidence is the idempotent way to reinforce a preference"
        super().__init__(message)


class NotAPreference(Refused):
    """Raised when a preference function names a Thing that exists but is not tagged ``#Preference``."""


def _snapshot(record: ThingRecord | RelationshipRecord) -> dict[str, Any]:
    """Render a record as the JSON-safe dict the journal stores in ``before`` / ``after``."""
    return record.model_dump(mode="json")


def _journalled(
    session: Session,
    *,
    actor: Actor,
    operation: Operation,
    entity_type: EntityType,
    entity_id: uuid.UUID,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> JournalRecord:
    """Append the journal entry for a mutation. Called by every public function in this module."""
    entry = JournalRecord(
        occurred_at=datetime.now(UTC),
        actor=actor,
        operation=operation,
        entity_type=entity_type,
        entity_id=entity_id,
        before=before,
        after=after,
    )
    session.add(entry)
    return entry


def _require_thing(session: Session, thing_id: uuid.UUID, *, lock: bool = False) -> ThingRecord:
    if lock:
        # populate_existing: a copy already in the identity map would otherwise keep its unlocked values.
        thing = session.exec(
            select(ThingRecord)
            .where(col(ThingRecord.id) == thing_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
    else:
        thing = session.get(ThingRecord, thing_id)
    if thing is None:
        raise ThingNotFound(f"no Thing with id {thing_id}")
    return thing


def _insert_thing(
    session: Session,
    *,
    actor: Actor,
    title: str,
    description: str | None = None,
    notes: dict[str, str] | None = None,
    tags: list[str] | None = None,
    urls: dict[str, str] | None = None,
    checkin_date: date | None = None,
    priority: float = 0.0,
    active: bool = True,
    thing_id: uuid.UUID | None = None,
) -> ThingRecord:
    """Add a Thing and its journal entry without committing, so several mutations can share one.

    Every public function in this module still commits; this half exists for the ones that must
    write more than one row or not write at all.
    """
    check_thing_fields(title=title, description=description, notes=notes, tags=tags, urls=urls, priority=priority)
    now = datetime.now(UTC)
    thing = ThingRecord(
        # An explicit ``id=None`` would defeat the field's default_factory, so pass one or neither.
        **({"id": thing_id} if thing_id is not None else {}),
        title=title,
        description=description,
        notes=notes if notes is not None else {},
        tags=tags if tags is not None else [],
        urls=urls if urls is not None else {},
        checkin_date=checkin_date,
        priority=priority,
        active=active,
        created_at=now,
        updated_at=now,
    )
    session.add(thing)
    session.flush()
    _journalled(
        session,
        actor=actor,
        operation=Operation.CREATE,
        entity_type=EntityType.THING,
        entity_id=thing.id,
        before=None,
        after=_snapshot(thing),
    )
    return thing


def create_thing(
    session: Session,
    *,
    actor: Actor,
    title: str,
    description: str | None = None,
    notes: dict[str, str] | None = None,
    tags: list[str] | None = None,
    urls: dict[str, str] | None = None,
    checkin_date: date | None = None,
    priority: float = 0.0,
    active: bool = True,
) -> ThingRecord:
    """Create a Thing and journal it as one ``create`` entry with no ``before``.

    A capture is tagged ``NEW_TAG`` and dated tomorrow unless dated already, and Reli's own records
    get neither: see :func:`backend.thing_rules.capture_defaults` (#1516).
    """
    check_thing_fields(title=title, description=description, notes=notes, tags=tags, urls=urls, priority=priority)
    tags, checkin_date = capture_defaults(tags, checkin_date, datetime.now(UTC))

    thing = _insert_thing(
        session,
        actor=actor,
        title=title,
        description=description,
        notes=notes,
        tags=tags,
        urls=urls,
        checkin_date=checkin_date,
        priority=priority,
        active=active,
    )
    session.commit()
    session.refresh(thing)
    return thing


def _stands_as_evidence(session: Session, thing_id: uuid.UUID) -> bool:
    return (
        session.exec(
            select(RelationshipRecord.id)
            .where(
                RelationshipRecord.source_thing_id == thing_id,
                RelationshipRecord.relationship_type == RelationshipType.EVIDENCE_FOR,
            )
            .limit(1)
        ).first()
        is not None
    )


def update_thing(
    session: Session,
    *,
    actor: Actor,
    thing_id: uuid.UUID,
    title: str | None = None,
    description: str | None = None,
    notes: dict[str, str] | None = None,
    tags: list[str] | None = None,
    urls: dict[str, str] | None = None,
    checkin_date: date | None = None,
    priority: float | None = None,
    active: bool | None = None,
    expected_updated_at: datetime | None = None,
) -> ThingRecord:
    """Update the fields that are given and journal the change as one ``update`` entry.

    Every field **replaces** the stored value; nothing is merged. Passing ``notes`` writes exactly
    that mapping, passing ``tags`` writes exactly that list. Merge semantics cannot express removal,
    so callers that want to add a note read the current value and pass the union.

    A field left as ``None`` is not touched, which means this function cannot clear a nullable
    field. Whoever needs an explicit clear adds it.

    The row is locked for the call, so a concurrent writer to the same Thing waits rather than
    interleaving (#1705). A union computed from an earlier read can still be stale; passing that
    read's ``updated_at`` as *expected_updated_at* refuses the write with :class:`StaleWrite`,
    writing nothing, when the Thing has changed since.
    """
    check_thing_fields(title=title, description=description, notes=notes, tags=tags, urls=urls, priority=priority)
    thing = _require_thing(session, thing_id, lock=True)
    if expected_updated_at is not None:
        if expected_updated_at.utcoffset() is None:
            raise ValueError("expected_updated_at must carry the UTC offset get_thing returns with updated_at")
        if expected_updated_at != thing.updated_at:
            raise StaleWrite(
                f"Thing {thing.id} changed at {thing.updated_at.isoformat()} after the read this write was "
                "based on; read it again and reapply the change"
            )
    check_heartbeat_kept(thing.id, thing.tags, tags, active, checkin_date, now=datetime.now(UTC))
    check_rejection_kept(thing.id, thing.tags, tags, thing.notes, notes)
    if tags is not None:
        check_evidence_source_kept(thing.id, thing.tags, tags, is_evidence=_stands_as_evidence(session, thing.id))
    before = _snapshot(thing)

    updates = {
        "title": title,
        "description": description,
        "notes": notes,
        "tags": tags,
        "urls": urls,
        "checkin_date": checkin_date,
        "priority": priority,
        "active": active,
    }
    for name, value in updates.items():
        if value is not None:
            setattr(thing, name, value)
    thing.updated_at = datetime.now(UTC)

    session.add(thing)
    session.flush()
    _journalled(
        session,
        actor=actor,
        operation=Operation.UPDATE,
        entity_type=EntityType.THING,
        entity_id=thing.id,
        before=before,
        after=_snapshot(thing),
    )
    session.commit()
    session.refresh(thing)
    return thing


def backfill_checkin_dates(session: Session, *, now: datetime) -> int:
    """Date every active capture that has none, as #1516's default would have, and return the count.

    The one-off backfill for #1517: a Thing captured before the default existed has no check-in
    date and so never surfaces. Each such Thing that :func:`is_followed_up` gets a date, spread
    ``BACKFILL_PER_DAY`` to a day from tomorrow in ``OWNER_TIMEZONE``, oldest capture first, so the
    backlog does not all fall due on one morning; one with no description is a bare capture that
    was never filled in, so it is marked ``NEW_TAG`` as well. Archived Things, Reli's own records,
    ideas and anything already dated are left alone, which is what makes a second run touch nothing.

    Every write is journalled as an ``update`` by ``Actor.CLAUDE_SCHEDULED``: a bulk pass
    attributed to ``user`` would read, to the learning pass, as the owner having touched every
    Thing in one second.

    Unlike the rest of this module this does not commit. It runs inside the migration's
    transaction, which commits or rolls back the whole backfill with the revision.
    """
    undated = session.exec(
        select(ThingRecord)
        .where(col(ThingRecord.active).is_(True), col(ThingRecord.checkin_date).is_(None))
        .order_by(col(ThingRecord.created_at).asc(), col(ThingRecord.id).asc())
    ).all()
    captures = [thing for thing in undated if is_followed_up(thing.tags)]

    for position, thing in enumerate(captures):
        before = _snapshot(thing)
        thing.tags, thing.checkin_date = backfill_defaults(
            tags=thing.tags, description=thing.description, position=position, now=now
        )
        thing.updated_at = now
        session.add(thing)
        session.flush()
        _journalled(
            session,
            actor=Actor.CLAUDE_SCHEDULED,
            operation=Operation.UPDATE,
            entity_type=EntityType.THING,
            entity_id=thing.id,
            before=before,
            after=_snapshot(thing),
        )
    session.flush()
    return len(captures)


#: Whether ``:goal`` is ``:start`` or below it in the ``ChildOf`` tree, following edges parent →
#: child. ``UNION`` drops a Thing already reached, so the walk is bounded by the size of the graph
#: and ends even on a cycle written before #1696 refused them.
_CHILD_OF_REACHES = text(
    """
    WITH RECURSIVE below(thing_id) AS (
        SELECT CAST(:start AS uuid)
      UNION
        SELECT r.target_thing_id
        FROM below b
        JOIN relationships r ON r.source_thing_id = b.thing_id
        WHERE r.relationship_type = :child_of
    )
    SELECT EXISTS (SELECT 1 FROM below WHERE thing_id = :goal)
    """
)

#: Serialises every ``ChildOf`` insert until its transaction ends. Without it two transactions
#: under READ COMMITTED each miss the other's uncommitted edge, and ``A → B`` beside ``B → A``
#: passes both checks. The lock is global rather than per pair because a longer cycle is closed by
#: edges between different pairs.
_LOCK_CHILD_OF_WRITES = text("SELECT pg_advisory_xact_lock(hashtext('reli.ChildOf'))")


def _check_edge(
    session: Session,
    *,
    source_thing_id: uuid.UUID,
    target_thing_id: uuid.UUID,
    relationship_type: RelationshipType,
) -> None:
    """Refuse an edge the read path would misread (#1696), before anything is written.

    A self-loop of any type, and a ``ChildOf`` edge closing a cycle, would drop every Thing in it
    from the tree's top level while they still fall due; a ``Blocks`` self-loop blocks a Thing
    forever.
    """
    check_edge_shape(source_thing_id, target_thing_id, relationship_type)
    if relationship_type is RelationshipType.CHILD_OF:
        session.execute(_LOCK_CHILD_OF_WRITES)
        closes_cycle = session.execute(
            _CHILD_OF_REACHES,
            {"start": target_thing_id, "goal": source_thing_id, "child_of": RelationshipType.CHILD_OF.value},
        ).scalar_one()
        if closes_cycle:
            raise InvalidEdge(
                f"Thing {target_thing_id} is already a ChildOf ancestor of {source_thing_id}; "
                "the edge would close a cycle"
            )
    if relationship_type is RelationshipType.EVIDENCE_FOR:
        # A missing source is left to the foreign key, as for every other type. The shared lock
        # makes a concurrent retag wait, or makes this check see it once it commits (#1988).
        source = session.get(ThingRecord, source_thing_id, populate_existing=True, with_for_update={"read": True})
        if source is not None:
            check_evidence_source(source.id, source.tags)


def _insert_relationship(
    session: Session,
    *,
    actor: Actor,
    source_thing_id: uuid.UUID,
    target_thing_id: uuid.UUID,
    relationship_type: RelationshipType,
    context: str | None = None,
) -> RelationshipRecord:
    """Add a relationship and its journal entry without committing. See :func:`_insert_thing`."""
    relationship_type = RelationshipType(relationship_type)
    check_text("context", context, MAX_CONTEXT_CHARS)
    _check_edge(
        session,
        source_thing_id=source_thing_id,
        target_thing_id=target_thing_id,
        relationship_type=relationship_type,
    )
    relationship = RelationshipRecord(
        source_thing_id=source_thing_id,
        target_thing_id=target_thing_id,
        relationship_type=relationship_type,
        context=context,
        created_at=datetime.now(UTC),
    )
    session.add(relationship)
    session.flush()
    _journalled(
        session,
        actor=actor,
        operation=Operation.RELATE,
        entity_type=EntityType.RELATIONSHIP,
        entity_id=relationship.id,
        before=None,
        after=_snapshot(relationship),
    )
    return relationship


def relate(
    session: Session,
    *,
    actor: Actor,
    source_thing_id: uuid.UUID,
    target_thing_id: uuid.UUID,
    relationship_type: RelationshipType,
    context: str | None = None,
) -> RelationshipRecord:
    """Create a relationship and journal it as one ``relate`` entry.

    See :class:`~backend.db_models.RelationshipType` for what source and target mean per type.

    Raises ``ValueError`` for a type outside the five, before any statement is issued, so callers
    that resolve the type from outside the process get the offending value back rather than a
    constraint violation. Raises :class:`InvalidEdge`, writing nothing, for an edge from a Thing to
    itself, a ``ChildOf`` edge that would close a cycle, and an ``EvidenceFor`` edge from a Thing
    carrying one of Reli's own tags other than ``#Observation`` (#1696).

    An ``EvidenceFor`` edge is unique per (source, target): strength is the count of those edges,
    and ``EVIDENCE_FOR_UNIQUE_INDEX`` keeps a pair from carrying two. A second one raises
    :class:`DuplicateRelationship` naming the edge that stands, after the session has been rolled
    back — the refused edge and its journal entry go together, and so does anything else the
    session had not committed. The other four types are not constrained: a second ``References``
    edge with a different ``context`` is expressible, and so is a second anchor edge, which
    :func:`backend.queries.user_model` deduplicates on read.
    """
    try:
        relationship = _insert_relationship(
            session,
            actor=actor,
            source_thing_id=source_thing_id,
            target_thing_id=target_thing_id,
            relationship_type=relationship_type,
            context=context,
        )
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        existing = session.exec(
            select(RelationshipRecord).where(
                RelationshipRecord.source_thing_id == source_thing_id,
                RelationshipRecord.target_thing_id == target_thing_id,
                RelationshipRecord.relationship_type == RelationshipType(relationship_type),
            )
        ).first()
        if existing is None:
            raise
        raise DuplicateRelationship(existing) from exc
    session.refresh(relationship)
    return relationship


def _delete_relationship(session: Session, *, actor: Actor, relationship: RelationshipRecord) -> None:
    """Remove a relationship and its journal entry without committing. See :func:`_insert_thing`."""
    relationship_id = relationship.id
    before = _snapshot(relationship)
    session.delete(relationship)
    session.flush()
    _journalled(
        session,
        actor=actor,
        operation=Operation.UNRELATE,
        entity_type=EntityType.RELATIONSHIP,
        entity_id=relationship_id,
        before=before,
        after=None,
    )


def unrelate(session: Session, *, actor: Actor, relationship_id: uuid.UUID) -> None:
    """Remove a relationship and journal it as one ``unrelate`` entry with no ``after``.

    Refuses removing the ``#User`` anchor edge or an ``EvidenceFor`` edge on a rejected preference
    (:class:`RejectionProtected`), writing nothing. Locks the target Thing first so a concurrent
    :func:`reject_preference` cannot land in between.
    """
    relationship = session.get(RelationshipRecord, relationship_id)
    if relationship is None:
        raise ThingNotFound(f"no relationship with id {relationship_id}")
    target = _require_thing(session, relationship.target_thing_id, lock=True)
    check_rejection_edge_kept(
        relationship.source_thing_id,
        relationship.target_thing_id,
        relationship.relationship_type,
        target.tags,
    )

    _delete_relationship(session, actor=actor, relationship=relationship)
    session.commit()


def collapse_duplicate_evidence(session: Session) -> int:
    """Leave one ``EvidenceFor`` edge per (source, target) and return how many were removed.

    The one-off pass for #1536 that ``EVIDENCE_FOR_UNIQUE_INDEX`` needs before it can be built:
    until the index existed, a race in :func:`add_preference_evidence` or a repeated ``relate``
    could land two edges for the same pair, each one overstating a preference by one. The
    earliest edge of each pair stays — the order :func:`backend.queries.evidence_for` lists them
    in, so the survivor is the one the read path already showed first — and every later one is
    journalled as an ``unrelate`` with its snapshot in ``before``, so a removed edge's ``context``
    is still on the record.

    Every removal is journalled by ``Actor.CLAUDE_SCHEDULED``, as :func:`backfill_checkin_dates`
    is: the learning pass filters the journal by actor, and a migration attributed to ``user``
    would read as the owner's own behaviour.

    Unlike the rest of this module this does not commit. It runs inside the migration's
    transaction, which commits or rolls back the whole collapse with the revision.
    """
    edges = session.exec(
        select(RelationshipRecord)
        .where(col(RelationshipRecord.relationship_type) == RelationshipType.EVIDENCE_FOR)
        .order_by(
            col(RelationshipRecord.source_thing_id).asc(),
            col(RelationshipRecord.target_thing_id).asc(),
            col(RelationshipRecord.created_at).asc(),
            col(RelationshipRecord.id).asc(),
        )
    ).all()

    kept: set[tuple[uuid.UUID, uuid.UUID]] = set()
    removed = 0
    for edge in edges:
        pair = (edge.source_thing_id, edge.target_thing_id)
        if pair in kept:
            _delete_relationship(session, actor=Actor.CLAUDE_SCHEDULED, relationship=edge)
            removed += 1
        else:
            kept.add(pair)
    session.flush()
    return removed


# --- The user model --------------------------------------------------------


def get_or_create_user_anchor(session: Session, *, actor: Actor) -> ThingRecord:
    """The single ``#User`` Thing every preference hangs off, created on first use.

    Created lazily rather than at boot: a startup write has no honest actor to attribute, and it
    would put a journal entry nobody made into the learning pass's only input. Reads never create
    it — :func:`backend.queries.user_model` on a graph without an anchor simply has no edges to
    follow.
    """
    anchor = session.get(ThingRecord, USER_ANCHOR_ID)
    if anchor is not None:
        return anchor

    try:
        anchor = _insert_thing(
            session,
            actor=actor,
            thing_id=USER_ANCHOR_ID,
            title="User",
            description="The anchor every preference hangs off.",
            tags=[USER_TAG],
        )
        session.commit()
    except IntegrityError:
        # Two concurrent first writes both miss the get above; the primary key makes the loser fail
        # rather than create a second anchor, so the loser reads the winner's row.
        session.rollback()
        anchor = session.get(ThingRecord, USER_ANCHOR_ID)
        if anchor is None:
            raise
        return anchor

    session.refresh(anchor)
    return anchor


def record_preference(
    session: Session,
    *,
    actor: Actor,
    title: str,
    scope: str,
    evidence_ids: Sequence[uuid.UUID],
) -> ThingRecord:
    """Record a preference as its own Thing, anchored to ``#User`` and linked to its evidence.

    Evidence is required: a preference nobody can trace back to specific moments is the confidence
    float this design exists to avoid. Every evidence id is a **Thing** id — a relationship can only
    point at a Thing, so a journal entry becomes evidence by being wrapped in a Thing tagged
    ``#Observation`` carrying ``notes["journal_entry_id"]``.

    The anchor edge runs anchor → preference as a ``RelatedTo``; each evidence edge runs evidence →
    preference as an ``EvidenceFor``. ``RelationshipType`` leaves ``RelatedTo``'s direction unpinned,
    so it is pinned here because :func:`backend.queries.user_model` follows it.

    The preference Thing and all of its edges are written in one transaction, so a failure part-way
    cannot leave behind the evidence-less preference this function refuses to create.
    """
    # Checked before the anchor is written, so a refused preference leaves nothing behind.
    scope, wanted = normalise_preference(title, scope, evidence_ids)
    for evidence_id in wanted:
        evidence = _require_thing(session, evidence_id)
        check_evidence_source(evidence.id, evidence.tags)

    anchor = get_or_create_user_anchor(session, actor=actor)

    preference = _insert_thing(
        session,
        actor=actor,
        title=title,
        notes={"scope": scope},
        tags=[PREFERENCE_TAG],
    )
    _insert_relationship(
        session,
        actor=actor,
        source_thing_id=anchor.id,
        target_thing_id=preference.id,
        relationship_type=RelationshipType.RELATED_TO,
    )
    for evidence_id in wanted:
        _insert_relationship(
            session,
            actor=actor,
            source_thing_id=evidence_id,
            target_thing_id=preference.id,
            relationship_type=RelationshipType.EVIDENCE_FOR,
        )

    session.commit()
    session.refresh(preference)
    return preference


def _require_preference(session: Session, preference_id: uuid.UUID, *, lock: bool = False) -> ThingRecord:
    """A Thing that is not a preference exists, so ``ThingNotFound`` would be a lie."""
    preference = _require_thing(session, preference_id, lock=lock)
    if PREFERENCE_TAG not in preference.tags:
        raise NotAPreference(f"Thing {preference_id} is not tagged {PREFERENCE_TAG}")
    return preference


def add_preference_evidence(
    session: Session,
    *,
    actor: Actor,
    preference_id: uuid.UUID,
    evidence_id: uuid.UUID,
) -> ThingRecord:
    """Link one more piece of evidence to an existing preference, for when it is reinforced.

    Returns the preference rather than the edge: the reinforced preference and its new strength are
    what the caller asked about.

    Idempotent, and not as a nicety: strength *is* the count of these edges, so adding the same
    evidence twice would silently overstate the preference. Evidence already linked leaves the
    preference untouched and journals nothing. The lookup is the fast path; what makes the promise
    hold under concurrency is ``EVIDENCE_FOR_UNIQUE_INDEX``, which refuses the second of two calls
    that both missed the lookup, and the loser returns the preference as the winner left it.
    """
    preference = _require_preference(session, preference_id)
    _require_thing(session, evidence_id)

    already_linked = session.exec(
        select(RelationshipRecord).where(
            RelationshipRecord.source_thing_id == evidence_id,
            RelationshipRecord.target_thing_id == preference.id,
            RelationshipRecord.relationship_type == RelationshipType.EVIDENCE_FOR,
        )
    ).first()
    if already_linked is not None:
        return preference

    try:
        relate(
            session,
            actor=actor,
            source_thing_id=evidence_id,
            target_thing_id=preference.id,
            relationship_type=RelationshipType.EVIDENCE_FOR,
        )
    except DuplicateRelationship:
        # The race loser: ``relate`` has rolled the session back, so read the preference again
        # rather than return the expired object.
        preference = _require_preference(session, preference_id)
    return preference


def reject_preference(session: Session, *, actor: Actor, preference_id: uuid.UUID) -> ThingRecord:
    """Tag a preference ``#Rejected`` and journal who rejected it.

    The preference is not archived and not deleted: a rejected preference stays readable, both so
    the user can see it and so the learning pass can check it before deriving the same ground again.
    Rejecting an already-rejected preference changes nothing and journals nothing. The row is read
    locked, so a concurrent tag write is extended rather than overwritten (#1705).
    """
    preference = _require_preference(session, preference_id, lock=True)
    if REJECTED_TAG in preference.tags:
        return preference

    return update_thing(
        session,
        actor=actor,
        thing_id=preference.id,
        tags=[*preference.tags, REJECTED_TAG],
    )
