"""The semantics of the write path, beyond the journalling that test_journal.py covers."""

import json
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError
from sqlmodel import Session

from backend import service
from backend.db_models import (
    HABIT_TAG,
    INTERNAL_TAGS,
    NEW_TAG,
    OBSERVATION_TAG,
    PREFERENCE_TAG,
    REJECTED_TAG,
    SCHEDULED_TASK_TAG,
    USER_ANCHOR_ID,
    Actor,
    RelationshipType,
    ThingRecord,
)
from backend.queries import tree_level, user_model
from backend.service import (
    DuplicateRelationship,
    FieldTooLarge,
    InvalidEdge,
    RejectionProtected,
    StaleWrite,
    ThingNotFound,
    create_thing,
    record_preference,
    reject_preference,
    relate,
    unrelate,
    update_thing,
)
from backend.tests.conftest import is_blocking_another


def _journal_count(session):
    return session.execute(text("SELECT count(*) FROM journal")).scalar_one()


def test_create_thing_defaults(session):
    """The capture defaults — tomorrow and ``#New`` — are test_capture_defaults.py's; the rest are here."""
    thing = create_thing(session, actor=Actor.USER, title="bare")

    assert thing.description is None
    assert thing.notes == {}
    assert thing.tags == [NEW_TAG]
    assert thing.urls == {}
    assert thing.checkin_date is not None
    assert thing.priority == 0.0
    assert thing.active is True
    assert thing.created_at == thing.updated_at


def test_update_thing_replaces_rather_than_merges(session):
    thing = create_thing(
        session,
        actor=Actor.USER,
        title="notes",
        notes={"keep": "a", "drop": "b"},
        tags=["one", "two"],
        urls={"home": "https://example.test"},
    )

    updated = update_thing(
        session,
        actor=Actor.USER,
        thing_id=thing.id,
        notes={"keep": "z"},
        tags=["three"],
        urls={"docs": "https://docs.test"},
    )

    assert updated.notes == {"keep": "z"}
    assert updated.tags == ["three"]
    assert updated.urls == {"docs": "https://docs.test"}


def test_update_thing_leaves_untouched_fields_alone(session):
    thing = create_thing(session, actor=Actor.USER, title="title", description="description", priority=3.0)

    updated = update_thing(session, actor=Actor.USER, thing_id=thing.id, title="new title")

    assert updated.title == "new title"
    assert updated.description == "description"
    assert updated.priority == 3.0


def test_update_thing_advances_updated_at(session):
    thing = create_thing(session, actor=Actor.USER, title="stamped")
    original = thing.updated_at

    updated = update_thing(session, actor=Actor.USER, thing_id=thing.id, title="restamped")

    assert updated.updated_at > original
    assert updated.created_at == thing.created_at


def test_update_thing_rejects_an_unknown_id(session):
    with pytest.raises(ThingNotFound):
        update_thing(session, actor=Actor.USER, thing_id=uuid.uuid4(), title="nobody")


def test_relate_rejects_a_type_outside_the_five(session):
    """The column type rejects it before the database CHECK has to; test_schema.py covers the CHECK."""
    source = create_thing(session, actor=Actor.USER, title="source")
    target = create_thing(session, actor=Actor.USER, title="target")

    with pytest.raises(ValueError, match="Supersedes"):
        relate(
            session,
            actor=Actor.USER,
            source_thing_id=source.id,
            target_thing_id=target.id,
            relationship_type="Supersedes",
        )
    session.rollback()


def test_a_failed_mutation_leaves_no_journal_entry(session):
    """The row and its journal entry share one transaction, so neither survives a failure."""
    before_count = _journal_count(session)

    with pytest.raises(DatabaseError):
        relate(
            session,
            actor=Actor.USER,
            source_thing_id=uuid.uuid4(),
            target_thing_id=uuid.uuid4(),
            relationship_type=RelationshipType.BLOCKS,
        )
    session.rollback()

    assert _journal_count(session) == before_count


def test_relate_refuses_a_second_evidence_for_edge_and_names_the_existing_one(session):
    """Strength is the count of ``EvidenceFor`` edges, so the database keeps a pair from carrying two."""
    evidence = create_thing(session, actor=Actor.USER, title="evidence")
    supported = create_thing(session, actor=Actor.USER, title="supported")
    first = relate(
        session,
        actor=Actor.USER,
        source_thing_id=evidence.id,
        target_thing_id=supported.id,
        relationship_type=RelationshipType.EVIDENCE_FOR,
    )
    before_count = _journal_count(session)

    with pytest.raises(DuplicateRelationship, match=str(first.id)) as raised:
        relate(
            session,
            actor=Actor.USER,
            source_thing_id=evidence.id,
            target_thing_id=supported.id,
            relationship_type=RelationshipType.EVIDENCE_FOR,
            context="asserted again",
        )

    assert raised.value.existing.id == first.id
    assert "add_preference_evidence" in str(raised.value)
    assert _journal_count(session) == before_count


def test_relate_allows_a_second_references_edge_between_the_same_pair(session):
    """Only ``EvidenceFor`` is counted; the other four types may carry a second, differently-reasoned edge."""
    source = create_thing(session, actor=Actor.USER, title="source")
    target = create_thing(session, actor=Actor.USER, title="target")

    edges = [
        relate(
            session,
            actor=Actor.USER,
            source_thing_id=source.id,
            target_thing_id=target.id,
            relationship_type=RelationshipType.REFERENCES,
            context=context,
        )
        for context in ("cites the figures", "quotes the conclusion")
    ]

    stored = (
        session.execute(
            text("SELECT context FROM relationships WHERE source_thing_id = :src AND target_thing_id = :tgt"),
            {"src": source.id, "tgt": target.id},
        )
        .scalars()
        .all()
    )
    assert len({edge.id for edge in edges}) == 2
    assert sorted(stored) == ["cites the figures", "quotes the conclusion"]


def test_a_failed_evidence_for_mutation_still_raises_the_database_error(session):
    """A foreign-key failure on an ``EvidenceFor`` edge is not a duplicate, and comes back as itself."""
    before_count = _journal_count(session)

    with pytest.raises(DatabaseError) as raised:
        relate(
            session,
            actor=Actor.USER,
            source_thing_id=uuid.uuid4(),
            target_thing_id=uuid.uuid4(),
            relationship_type=RelationshipType.EVIDENCE_FOR,
        )
    session.rollback()

    assert not isinstance(raised.value, DuplicateRelationship)
    assert _journal_count(session) == before_count


# --- Edges the read path would misread (#1696) ------------------------------------------------------


def _relate(session, source, target, relationship_type):
    return relate(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        source_thing_id=source.id,
        target_thing_id=target.id,
        relationship_type=relationship_type,
    )


@pytest.mark.parametrize("relationship_type", list(RelationshipType))
def test_relate_refuses_a_self_loop_of_every_type(session, relationship_type):
    thing = create_thing(session, actor=Actor.USER, title="alone")
    before_count = _journal_count(session)

    with pytest.raises(ValueError, match="itself"):
        _relate(session, thing, thing, relationship_type)

    assert _journal_count(session) == before_count


def test_relate_refuses_a_child_of_cycle_and_the_tree_keeps_both_things(session):
    """A two-cycle would drop both Things from the top level: neither would be unclaimed."""
    a = create_thing(session, actor=Actor.USER, title="a")
    b = create_thing(session, actor=Actor.USER, title="b")
    _relate(session, a, b, RelationshipType.CHILD_OF)
    before_count = _journal_count(session)

    with pytest.raises(ValueError, match="cycle"):
        _relate(session, b, a, RelationshipType.CHILD_OF)

    assert _journal_count(session) == before_count
    assert a.id in {node.thing.id for node in tree_level(session)}
    assert [node.thing.id for node in tree_level(session, parent_id=a.id)] == [b.id]


def test_relate_refuses_a_child_of_edge_closing_a_longer_cycle(session):
    top, middle, bottom = (create_thing(session, actor=Actor.USER, title=title) for title in ("top", "mid", "low"))
    _relate(session, top, middle, RelationshipType.CHILD_OF)
    _relate(session, middle, bottom, RelationshipType.CHILD_OF)

    with pytest.raises(ValueError, match="cycle"):
        _relate(session, bottom, top, RelationshipType.CHILD_OF)


@pytest.mark.parametrize(
    ("held", "racing"),
    [
        pytest.param([("a", "b")], ("b", "a"), id="same-pair"),
        # A lock keyed on the edge's pair would let this one through: no held edge shares its pair.
        pytest.param([("a", "b"), ("b", "c")], ("c", "a"), id="across-pairs"),
    ],
)
def test_concurrent_child_of_edges_cannot_close_a_cycle_between_them(session, held, racing):
    """Each transaction's check misses the other's uncommitted edges unless the second one waits."""
    from backend.db_engine import get_engine

    things = {name: create_thing(session, actor=Actor.USER, title=name) for name in "abc"}
    session.commit()
    for source, target in held:
        service._insert_relationship(
            session,
            actor=Actor.CLAUDE_INTERACTIVE,
            source_thing_id=things[source].id,
            target_thing_id=things[target].id,
            relationship_type=RelationshipType.CHILD_OF,
        )
    outcome: list[BaseException] = []

    def close_the_cycle() -> None:
        with Session(get_engine()) as racer:
            try:
                _relate(racer, things[racing[0]], things[racing[1]], RelationshipType.CHILD_OF)
                racer.commit()
            except ValueError as exc:
                outcome.append(exc)

    racer = threading.Thread(target=close_the_cycle)
    racer.start()
    deadline = time.monotonic() + 15
    waited = False
    while racer.is_alive() and time.monotonic() < deadline:
        if is_blocking_another(session, "advisory"):
            waited = True
            break
        time.sleep(0.01)
    session.commit()
    racer.join(timeout=10)

    assert waited, (
        "the racing transaction never blocked on the advisory lock — the race was not set up, "
        "so the result says nothing about the cycle check"
    )
    assert not racer.is_alive()
    assert len(outcome) == 1 and "cycle" in str(outcome[0])
    edges = session.execute(text("SELECT count(*) FROM relationships WHERE relationship_type = 'ChildOf'")).scalar_one()
    assert edges == len(held)


def test_relate_allows_a_second_parent_and_a_reverse_edge_of_another_type(session):
    """Only a ``ChildOf`` path back to the source is a cycle; a diamond and a ``Blocks`` edge are not."""
    left, right, child = (create_thing(session, actor=Actor.USER, title=title) for title in ("l", "r", "c"))
    _relate(session, left, child, RelationshipType.CHILD_OF)
    _relate(session, right, child, RelationshipType.CHILD_OF)
    _relate(session, left, right, RelationshipType.CHILD_OF)

    _relate(session, child, left, RelationshipType.BLOCKS)


def test_the_cycle_check_ends_on_a_cycle_already_in_the_graph(session):
    """A cycle written before #1696 must not hang the walk that looks for a new one."""
    a, b, outside = (create_thing(session, actor=Actor.USER, title=title) for title in ("a", "b", "outside"))
    session.execute(
        text(
            "INSERT INTO relationships (id, source_thing_id, target_thing_id, relationship_type, created_at) "
            "VALUES (:one, :a, :b, 'ChildOf', now()), (:two, :b, :a, 'ChildOf', now())"
        ),
        {"one": uuid.uuid4(), "two": uuid.uuid4(), "a": a.id, "b": b.id},
    )
    session.commit()

    _relate(session, outside, a, RelationshipType.CHILD_OF)


@pytest.mark.parametrize("tag", [tag for tag in INTERNAL_TAGS if tag != OBSERVATION_TAG])
def test_relate_refuses_evidence_from_one_of_relis_own_records(session, tag):
    """A preference, the anchor, a heartbeat or a briefing as evidence is strength with no observation."""
    record = create_thing(session, actor=Actor.CLAUDE_SCHEDULED, title="internal", tags=[tag])
    supported = create_thing(session, actor=Actor.USER, title="supported")
    before_count = _journal_count(session)

    with pytest.raises(ValueError, match="evidence"):
        _relate(session, record, supported, RelationshipType.EVIDENCE_FOR)

    assert _journal_count(session) == before_count


def test_relate_accepts_an_observation_as_evidence(session):
    observation = create_thing(session, actor=Actor.CLAUDE_SCHEDULED, title="seen", tags=[OBSERVATION_TAG])
    supported = create_thing(session, actor=Actor.USER, title="supported")

    _relate(session, observation, supported, RelationshipType.EVIDENCE_FOR)


# --- Write bounds (#1478) --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", "t" * (service.MAX_TITLE_CHARS + 1)),
        ("description", "d" * (service.MAX_DESCRIPTION_CHARS + 1)),
        ("notes", {"long": "n" * service.MAX_MAPPING_BYTES}),
        ("urls", {"long": "https://example.test/" + "u" * service.MAX_MAPPING_BYTES}),
        ("tags", [f"#t{i}" for i in range(service.MAX_TAGS + 1)]),
        ("tags", ["#" + "x" * service.MAX_TAG_CHARS]),
    ],
)
def test_an_oversized_create_is_refused_before_anything_is_written(session, field, value):
    before = _journal_count(session)
    things = session.execute(text("SELECT count(*) FROM things")).scalar_one()

    with pytest.raises(FieldTooLarge, match=field.rstrip("s")):
        create_thing(session, actor=Actor.USER, **{"title": "ok", field: value})

    assert _journal_count(session) == before
    assert session.execute(text("SELECT count(*) FROM things")).scalar_one() == things


def test_a_value_at_every_bound_is_accepted(session):
    """The bounds are inclusive, and a mapping is measured as the UTF-8 JSON the column stores."""
    padding = service.MAX_MAPPING_BYTES - len('{"k": ""}')
    thing = create_thing(
        session,
        actor=Actor.USER,
        title="t" * service.MAX_TITLE_CHARS,
        description="d" * service.MAX_DESCRIPTION_CHARS,
        notes={"k": "n" * padding},
        tags=[f"#t{i}" for i in range(service.MAX_TAGS - 1)],
        urls={"k": "https://e.test/" + "u" * (padding - len("https://e.test/"))},
    )

    assert len(thing.title) == service.MAX_TITLE_CHARS
    assert len(thing.tags) == service.MAX_TAGS  # the 99 given and #New


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        " JavaScript:alert(1)",
        "data:text/html,<script>x</script>",
        "/relative",
        # Stricter than the view's isLinkable, whose parser repairs these into https://no-host/ and
        # http://example.test/: the service demands the // and the host as written.
        "https:no-host",
        "http:/example.test",
    ],
)
def test_a_url_that_is_not_absolute_http_is_refused_on_create_and_update(session, url):
    before = _journal_count(session)
    with pytest.raises(ValueError, match="http or https"):
        create_thing(session, actor=Actor.USER, title="ok", urls={"link": url})
    assert _journal_count(session) == before

    thing = create_thing(session, actor=Actor.USER, title="ok", urls={"home": "https://example.test"})
    before = _journal_count(session)
    with pytest.raises(ValueError, match="http or https"):
        update_thing(session, actor=Actor.USER, thing_id=thing.id, urls={"home": "https://example.test", "link": url})

    session.refresh(thing)
    assert thing.urls == {"home": "https://example.test"}
    assert _journal_count(session) == before


@pytest.mark.parametrize("url", ["HTTP://example.test", " https://example.test"])
def test_a_url_the_parser_reads_as_http_is_accepted_as_given(session, url):
    """The scheme is decided as a URL parser reads it, so case and a pasted leading space pass."""
    thing = create_thing(session, actor=Actor.USER, title="ok", urls={"link": url})
    assert thing.urls == {"link": url}

    update_thing(session, actor=Actor.USER, thing_id=thing.id, urls={"link": url, "other": url})
    session.refresh(thing)
    assert thing.urls == {"link": url, "other": url}


def test_an_oversized_update_is_refused_and_the_thing_is_untouched(session):
    thing = create_thing(session, actor=Actor.USER, title="before")
    before = _journal_count(session)

    with pytest.raises(FieldTooLarge, match="title"):
        update_thing(session, actor=Actor.USER, thing_id=thing.id, title="t" * (service.MAX_TITLE_CHARS + 1))

    session.refresh(thing)
    assert thing.title == "before"
    assert _journal_count(session) == before


@pytest.mark.parametrize("priority", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_priority_is_refused_on_create_and_update(session, priority):
    thing = create_thing(session, actor=Actor.USER, title="ok", priority=1.0)
    before = _journal_count(session)

    with pytest.raises(ValueError, match="finite"):
        create_thing(session, actor=Actor.USER, title="ok", priority=priority)
    with pytest.raises(ValueError, match="finite"):
        update_thing(session, actor=Actor.USER, thing_id=thing.id, priority=priority)

    session.refresh(thing)
    assert thing.priority == 1.0
    assert _journal_count(session) == before


def test_an_update_checks_only_the_fields_it_passes(session):
    """A Thing stored before the bounds existed stays updatable through the fields within them."""
    thing = create_thing(session, actor=Actor.USER, title="legacy")
    session.execute(text("UPDATE things SET title = :t WHERE id = :id"), {"t": "x" * 2000, "id": thing.id})
    session.commit()

    updated = update_thing(session, actor=Actor.USER, thing_id=thing.id, tags=["#Kept"])

    assert updated.tags == ["#Kept"]


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ({"active": False}, "archived"),
        ({"tags": ["#Other"]}, "keep that tag"),
        ({"tags": []}, "keep that tag"),
        ({"checkin_date": date.today() + timedelta(days=30)}, "cannot be later"),
    ],
)
def test_a_heartbeat_cannot_be_archived_lose_its_tag_or_be_dated_far_ahead(session, change, refusal):
    """#1704, #1806: each write would hide a missed scheduled run instead of reporting it."""
    heartbeat = create_thing(session, actor=Actor.CLAUDE_SCHEDULED, title="Resolution pass", tags=[SCHEDULED_TASK_TAG])
    before = _journal_count(session)

    with pytest.raises(ValueError, match=refusal):
        update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=heartbeat.id, **change)

    session.refresh(heartbeat)
    assert heartbeat.active is True
    assert heartbeat.tags == [SCHEDULED_TASK_TAG]
    assert heartbeat.checkin_date is None
    assert _journal_count(session) == before


def test_a_heartbeat_still_takes_its_routine_writes(session, monkeypatch):
    heartbeat = create_thing(session, actor=Actor.CLAUDE_SCHEDULED, title="Learning pass", tags=[SCHEDULED_TASK_TAG])

    class _FixedUtc(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 15, 12, 0, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(service, "datetime", _FixedUtc)
    tomorrow = date(2026, 7, 16)

    updated = update_thing(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        thing_id=heartbeat.id,
        checkin_date=tomorrow,
        tags=[SCHEDULED_TASK_TAG, "#Kept"],
        active=True,
    )

    assert updated.checkin_date == tomorrow
    assert updated.tags == [SCHEDULED_TASK_TAG, "#Kept"]


def test_a_heartbeat_may_be_dated_up_to_the_bound_and_no_further(session, monkeypatch):
    """#1806: the bound is counted in owner-local days, so the day after tomorrow is the last allowed."""
    heartbeat = create_thing(
        session, actor=Actor.CLAUDE_SCHEDULED, title="Morning conversation", tags=[SCHEDULED_TASK_TAG]
    )

    class _LateEveningUtc(datetime):
        """23:30 UTC on 15 July, already 16 July in London: the UTC day and the owner's day differ."""

        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 15, 23, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(service, "datetime", _LateEveningUtc)
    latest = date(2026, 7, 16) + timedelta(days=service.HEARTBEAT_MAX_DAYS_AHEAD)

    updated = update_thing(session, actor=Actor.CLAUDE_SCHEDULED, thing_id=heartbeat.id, checkin_date=latest)
    assert updated.checkin_date == latest

    with pytest.raises(ValueError, match="cannot be later"):
        update_thing(
            session, actor=Actor.CLAUDE_SCHEDULED, thing_id=heartbeat.id, checkin_date=latest + timedelta(days=1)
        )


def test_a_heartbeat_cannot_be_dated_three_days_ahead(session, monkeypatch):
    """#1806: pins the issue's own bound (2 days) with a literal day count rather than one derived
    from HEARTBEAT_MAX_DAYS_AHEAD, so a widened constant fails this test instead of shipping
    unnoticed. The clock is fixed, as in the boundary test above, so the owner-local day is exact
    and the assertion can't flake near a UTC/London day boundary."""
    heartbeat = create_thing(session, actor=Actor.CLAUDE_SCHEDULED, title="Learning pass", tags=[SCHEDULED_TASK_TAG])

    class _FixedUtc(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 15, 12, 0, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(service, "datetime", _FixedUtc)

    with pytest.raises(ValueError, match="cannot be later"):
        update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=heartbeat.id, checkin_date=date(2026, 7, 18))


def test_an_ordinary_thing_may_still_be_dated_far_ahead(session):
    """#1806: the bound guards heartbeats only, not every Thing's checkin_date."""
    thing = create_thing(session, actor=Actor.USER, title="Renew passport", tags=["#Project"])
    later = date.today() + timedelta(days=365)

    updated = update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=thing.id, checkin_date=later)

    assert updated.checkin_date == later


@pytest.mark.parametrize("tags", [[PREFERENCE_TAG], []])
@pytest.mark.parametrize("actor", [Actor.CLAUDE_INTERACTIVE, Actor.CLAUDE_SCHEDULED, Actor.USER])
def test_a_rejection_cannot_be_dropped_by_a_tags_write(session, tags, actor):
    """#1807: dropping the tag would put the rejected preference back in the model."""
    preference = create_thing(
        session, actor=Actor.CLAUDE_SCHEDULED, title="Avoids Friday meetings", tags=[PREFERENCE_TAG, REJECTED_TAG]
    )
    before = _journal_count(session)

    with pytest.raises(ValueError, match="must keep"):
        update_thing(session, actor=actor, thing_id=preference.id, tags=tags)

    session.refresh(preference)
    assert preference.tags == [PREFERENCE_TAG, REJECTED_TAG]
    assert _journal_count(session) == before


def test_a_rejected_preference_still_takes_tag_writes_that_keep_it(session):
    preference = create_thing(
        session, actor=Actor.CLAUDE_SCHEDULED, title="Avoids Friday meetings", tags=[PREFERENCE_TAG, REJECTED_TAG]
    )

    updated = update_thing(
        session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=preference.id, tags=[PREFERENCE_TAG, REJECTED_TAG, "#Kept"]
    )

    assert updated.tags == [PREFERENCE_TAG, REJECTED_TAG, "#Kept"]


def test_a_rejected_preference_still_takes_writes_that_leave_its_tags_alone(session):
    preference = create_thing(
        session, actor=Actor.CLAUDE_SCHEDULED, title="Avoids Friday meetings", tags=[PREFERENCE_TAG, REJECTED_TAG]
    )

    updated = update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=preference.id, priority=0.5)

    assert updated.priority == 0.5
    assert updated.tags == [PREFERENCE_TAG, REJECTED_TAG]


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ({"tags": [REJECTED_TAG]}, "must keep"),
        ({"notes": {"scope": "planning"}}, "scope"),
    ],
)
def test_a_rejected_preference_cannot_drop_preference_tag_or_change_scope(session, change, refusal):
    """#1974: dropping #Preference or rewriting scope would hide the rejection from user_model."""
    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="moved Friday meeting")
    preference = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Avoids Friday meetings",
        scope="scheduling",
        evidence_ids=[evidence.id],
    )
    reject_preference(session, actor=Actor.USER, preference_id=preference.id)
    before = _journal_count(session)

    with pytest.raises(RejectionProtected, match=refusal):
        update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=preference.id, **change)

    session.refresh(preference)
    assert preference.tags == [PREFERENCE_TAG, REJECTED_TAG]
    assert preference.notes == {"scope": "scheduling"}
    assert _journal_count(session) == before
    assert [found.thing.id for found in user_model(session, scope="scheduling", include_rejected=True)] == [
        preference.id
    ]


def test_a_rejected_preference_still_takes_notes_that_keep_its_scope(session):
    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="moved Friday meeting")
    preference = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Avoids Friday meetings",
        scope="scheduling",
        evidence_ids=[evidence.id],
    )
    reject_preference(session, actor=Actor.USER, preference_id=preference.id)

    updated = update_thing(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        thing_id=preference.id,
        notes={"scope": "scheduling", "why": "owner wants Friday meetings"},
    )

    assert updated.notes == {"scope": "scheduling", "why": "owner wants Friday meetings"}
    assert [found.thing.id for found in user_model(session, scope="scheduling", include_rejected=True)] == [
        preference.id
    ]


def test_unrelate_refuses_anchor_and_evidence_edges_on_a_rejected_preference(session):
    """#1974: unlinking the anchor or evidence edge would hide a rejected preference from user_model."""
    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="moved Friday meeting")
    preference = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Avoids Friday meetings",
        scope="scheduling",
        evidence_ids=[evidence.id],
    )
    reject_preference(session, actor=Actor.USER, preference_id=preference.id)
    edges = session.execute(
        text("SELECT id, relationship_type FROM relationships WHERE target_thing_id = :id"),
        {"id": preference.id},
    ).all()
    assert {rel_type for _, rel_type in edges} == {
        RelationshipType.RELATED_TO.value,
        RelationshipType.EVIDENCE_FOR.value,
    }
    before = _journal_count(session)

    for edge_id, _ in edges:
        with pytest.raises(RejectionProtected):
            unrelate(session, actor=Actor.CLAUDE_INTERACTIVE, relationship_id=edge_id)

    assert _journal_count(session) == before
    (found,) = user_model(session, scope="scheduling", include_rejected=True)
    assert found.thing.id == preference.id
    assert [item.id for item in found.evidence] == [evidence.id]


def test_unrelate_allows_other_edges_on_rejected_preference_and_edges_on_live_preference(session):
    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="moved Friday meeting")
    other = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="unrelated note")
    rejected = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Avoids Friday meetings",
        scope="scheduling",
        evidence_ids=[evidence.id],
    )
    reject_preference(session, actor=Actor.USER, preference_id=rejected.id)
    ref_edge = relate(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        source_thing_id=other.id,
        target_thing_id=rejected.id,
        relationship_type=RelationshipType.REFERENCES,
    )
    side_related = relate(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        source_thing_id=other.id,
        target_thing_id=rejected.id,
        relationship_type=RelationshipType.RELATED_TO,
    )

    unrelate(session, actor=Actor.CLAUDE_INTERACTIVE, relationship_id=ref_edge.id)
    unrelate(session, actor=Actor.CLAUDE_INTERACTIVE, relationship_id=side_related.id)

    live = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Prefers short titles",
        scope="capture",
        evidence_ids=[evidence.id],
    )
    live_edges = (
        session.execute(
            text("SELECT id FROM relationships WHERE target_thing_id = :id"),
            {"id": live.id},
        )
        .scalars()
        .all()
    )
    for edge_id in live_edges:
        unrelate(session, actor=Actor.CLAUDE_INTERACTIVE, relationship_id=edge_id)

    assert user_model(session, scope="capture") == []
    assert [found.thing.id for found in user_model(session, scope="scheduling", include_rejected=True)] == [rejected.id]


@pytest.mark.parametrize("rejected", [False, True])
def test_standing_evidence_cannot_be_retagged_as_relis_own_record(session, rejected):
    """#1988: retagging an evidence source as Reli's own record is refused, keeping live and rejected preferences."""
    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="rewrote title shorter")
    preference = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Prefers short titles",
        scope="capture",
        evidence_ids=[evidence.id],
    )
    if rejected:
        reject_preference(session, actor=Actor.USER, preference_id=preference.id)
    original_tags = list(evidence.tags)
    before = _journal_count(session)

    with pytest.raises(InvalidEdge, match=HABIT_TAG):
        update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=evidence.id, tags=[HABIT_TAG])
    session.rollback()

    session.refresh(evidence)
    assert evidence.tags == original_tags
    assert _journal_count(session) == before
    (found,) = user_model(session, scope="capture", include_rejected=True)
    assert found.thing.id == preference.id
    assert [item.id for item in found.evidence] == [evidence.id]

    updated = update_thing(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        thing_id=evidence.id,
        tags=[OBSERVATION_TAG, "#Kept"],
    )
    assert updated.tags == [OBSERVATION_TAG, "#Kept"]


def test_non_evidence_things_can_still_be_retagged_as_relis_own_record(session):
    """#1988: the retag refusal applies only to Things that are sources of an EvidenceFor edge."""
    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="rewrote title shorter")
    preference = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Prefers short titles",
        scope="capture",
        evidence_ids=[evidence.id],
    )
    unrelated = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="standalone note")
    linked = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="linked note")
    relate(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        source_thing_id=linked.id,
        target_thing_id=preference.id,
        relationship_type=RelationshipType.RELATED_TO,
    )

    updated_unrelated = update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=unrelated.id, tags=[HABIT_TAG])
    updated_linked = update_thing(session, actor=Actor.CLAUDE_INTERACTIVE, thing_id=linked.id, tags=[HABIT_TAG])
    updated_preference = update_thing(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        thing_id=preference.id,
        tags=[*preference.tags, HABIT_TAG],
    )

    assert updated_unrelated.tags == [HABIT_TAG]
    assert updated_linked.tags == [HABIT_TAG]
    assert HABIT_TAG in updated_preference.tags


def test_a_concurrent_tag_write_survives_a_rejection(session):
    """#1705: the rejection extends the tags as they stand when it writes, not as it first read them."""
    from backend.db_engine import get_engine

    preference = create_thing(session, actor=Actor.CLAUDE_SCHEDULED, title="Short replies", tags=[PREFERENCE_TAG])
    session.commit()
    session.execute(
        text("UPDATE things SET tags = tags || '[\"#Other\"]'::jsonb WHERE id = :id"), {"id": preference.id}
    )

    def reject() -> None:
        with Session(get_engine()) as racer:
            service.reject_preference(racer, actor=Actor.USER, preference_id=preference.id)

    _race_against_open_transaction(session, reject)

    session.refresh(preference)
    assert preference.tags == [PREFERENCE_TAG, "#Other", REJECTED_TAG]


def test_unrelate_waits_for_a_concurrent_rejection_and_is_refused(session):
    """#1974: unrelate locks the target Thing so an overlapping rejection blocks and refuses it."""
    from backend.db_engine import get_engine

    evidence = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="moved Friday meeting")
    preference = record_preference(
        session,
        actor=Actor.CLAUDE_SCHEDULED,
        title="Avoids Friday meetings",
        scope="scheduling",
        evidence_ids=[evidence.id],
    )
    edge_id = session.execute(
        text("SELECT id FROM relationships WHERE target_thing_id = :id AND relationship_type = :rel_type"),
        {"id": preference.id, "rel_type": RelationshipType.EVIDENCE_FOR.value},
    ).scalar_one()
    before = _journal_count(session)
    session.commit()
    session.execute(
        text("UPDATE things SET tags = tags || CAST(:tag AS jsonb) WHERE id = :id"),
        {"id": preference.id, "tag": json.dumps([REJECTED_TAG])},
    )

    outcome: list[BaseException | None] = []

    def remove_edge() -> None:
        with Session(get_engine()) as racer:
            try:
                unrelate(racer, actor=Actor.CLAUDE_INTERACTIVE, relationship_id=edge_id)
            except BaseException as exc:
                outcome.append(exc)
            else:
                outcome.append(None)

    _race_against_open_transaction(session, remove_edge)

    assert len(outcome) == 1 and isinstance(outcome[0], RejectionProtected), outcome
    assert _journal_count(session) == before
    (found,) = user_model(session, scope="scheduling", include_rejected=True)
    assert found.thing.id == preference.id
    assert [item.id for item in found.evidence] == [evidence.id]


def test_relate_evidence_waits_for_a_concurrent_retag_and_is_refused(session):
    """#1988: _check_edge takes a shared lock on the source so an overlapping retag blocks and refuses it."""
    from backend.db_engine import get_engine

    source = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="observed moment")
    target = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="preference candidate")
    before = _journal_count(session)
    session.commit()
    session.execute(
        text("UPDATE things SET tags = CAST(:tags AS jsonb) WHERE id = :id"),
        {"id": source.id, "tags": json.dumps([HABIT_TAG])},
    )

    outcome: list[BaseException | None] = []

    def attach_evidence() -> None:
        with Session(get_engine()) as racer:
            # SQLAlchemy's identity map holds clean objects weakly; keep a strong reference so
            # populate_existing=True is what refreshes the stale copy after the retag commits.
            stale = racer.get(ThingRecord, source.id)
            assert stale is not None
            try:
                relate(
                    racer,
                    actor=Actor.CLAUDE_INTERACTIVE,
                    source_thing_id=source.id,
                    target_thing_id=target.id,
                    relationship_type=RelationshipType.EVIDENCE_FOR,
                )
            except BaseException as exc:
                outcome.append(exc)
            else:
                outcome.append(None)
            assert stale.id == source.id

    _race_against_open_transaction(session, attach_evidence)

    assert len(outcome) == 1 and isinstance(outcome[0], InvalidEdge), outcome
    assert _journal_count(session) == before


def test_update_thing_waits_for_a_concurrent_evidence_edge_and_is_refused(session):
    """#1988: update_thing waits for a concurrent EvidenceFor write's shared lock and sees the committed edge."""
    from backend.db_engine import get_engine

    source = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="observed moment")
    target = create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title="preference candidate")
    original_tags = list(source.tags)
    before = _journal_count(session)
    session.commit()
    service._insert_relationship(
        session,
        actor=Actor.CLAUDE_INTERACTIVE,
        source_thing_id=source.id,
        target_thing_id=target.id,
        relationship_type=RelationshipType.EVIDENCE_FOR,
    )

    outcome: list[BaseException | None] = []

    def retag_source() -> None:
        with Session(get_engine()) as racer:
            try:
                update_thing(racer, actor=Actor.CLAUDE_INTERACTIVE, thing_id=source.id, tags=[HABIT_TAG])
            except BaseException as exc:
                outcome.append(exc)
            else:
                outcome.append(None)

    _race_against_open_transaction(session, retag_source)

    assert len(outcome) == 1 and isinstance(outcome[0], InvalidEdge), outcome
    session.refresh(source)
    assert source.tags == original_tags
    # Only the committed EvidenceFor edge is journalled; the refused update writes nothing.
    assert _journal_count(session) == before + 1


def test_an_update_waits_for_a_concurrent_write_and_journals_what_it_found(session):
    """#1705: the update reads the row as the concurrent write left it, not as it stood before."""
    from backend.db_engine import get_engine

    thing = create_thing(session, actor=Actor.USER, title="first", tags=["#A"])
    session.commit()
    session.execute(text("UPDATE things SET title = 'second' WHERE id = :id"), {"id": thing.id})
    before = _journal_count(session)

    def update() -> None:
        with Session(get_engine()) as racer:
            update_thing(racer, actor=Actor.USER, thing_id=thing.id, tags=["#A", "#B"])

    _race_against_open_transaction(session, update)

    entry = session.execute(
        text("SELECT before, after FROM journal WHERE entity_id = :id ORDER BY id DESC LIMIT 1"),
        {"id": str(thing.id)},
    ).one()
    assert _journal_count(session) == before + 1
    assert entry.before["title"] == "second"
    assert entry.after["title"] == "second"
    assert entry.after["tags"] == ["#A", "#B"]


def _race_against_open_transaction(session, write) -> None:
    """Run *write* in a thread while *session* holds an uncommitted change, committing it once *write* waits."""
    racer = threading.Thread(target=write)
    racer.start()
    deadline = time.monotonic() + 15
    waited = False
    while racer.is_alive() and time.monotonic() < deadline:
        if is_blocking_another(session):
            waited = True
            break
        time.sleep(0.01)
    session.commit()
    racer.join(timeout=10)

    assert waited, "the write never blocked on the open transaction's lock — the race was not set up"
    assert not racer.is_alive(), "the racing write did not finish after the commit"


def test_a_write_based_on_a_stale_read_is_refused_whole(session):
    thing = create_thing(session, actor=Actor.USER, title="t", tags=["#A"])
    read_at = thing.updated_at
    update_thing(session, actor=Actor.USER, thing_id=thing.id, tags=["#A", "#B"])
    before = _journal_count(session)

    with pytest.raises(StaleWrite, match=str(thing.id)):
        update_thing(session, actor=Actor.USER, thing_id=thing.id, tags=["#A", "#C"], expected_updated_at=read_at)

    session.refresh(thing)
    assert thing.tags == ["#A", "#B"]
    assert _journal_count(session) == before

    updated = update_thing(
        session, actor=Actor.USER, thing_id=thing.id, tags=["#A", "#B", "#C"], expected_updated_at=thing.updated_at
    )
    assert updated.tags == ["#A", "#B", "#C"]


def test_a_naive_expected_updated_at_is_refused_as_malformed_not_stale(session):
    thing = create_thing(session, actor=Actor.USER, title="t")

    with pytest.raises(ValueError, match="offset") as refusal:
        update_thing(
            session,
            actor=Actor.USER,
            thing_id=thing.id,
            title="u",
            expected_updated_at=thing.updated_at.replace(tzinfo=None),
        )

    assert not isinstance(refusal.value, StaleWrite)


def test_an_oversized_relationship_context_is_refused(session):
    a = create_thing(session, actor=Actor.USER, title="a")
    b = create_thing(session, actor=Actor.USER, title="b")
    before = _journal_count(session)

    with pytest.raises(FieldTooLarge, match="context"):
        relate(
            session,
            actor=Actor.USER,
            source_thing_id=a.id,
            target_thing_id=b.id,
            relationship_type=RelationshipType.RELATED_TO,
            context="c" * (service.MAX_CONTEXT_CHARS + 1),
        )

    assert _journal_count(session) == before


@pytest.mark.parametrize(
    ("title", "scope", "field"),
    [("t" * (service.MAX_TITLE_CHARS + 1), "planning", "title"), ("ok", "s" * (service.MAX_SCOPE_CHARS + 1), "scope")],
)
def test_an_oversized_preference_leaves_nothing_behind(session, title, scope, field):
    """Refused before the ``#User`` anchor is created, so the refusal writes nothing at all."""
    evidence = create_thing(session, actor=Actor.USER, title="evidence")
    before = _journal_count(session)

    with pytest.raises(FieldTooLarge, match=field):
        service.record_preference(session, actor=Actor.USER, title=title, scope=scope, evidence_ids=[evidence.id])

    assert _journal_count(session) == before
    assert session.get(ThingRecord, USER_ANCHOR_ID) is None
