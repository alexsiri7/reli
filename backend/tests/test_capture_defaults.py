"""What a capture gets on create, and what Reli's own records do not (#1516).

A Thing with no check-in date never surfaces again, so ``create_thing`` dates a capture tomorrow and
marks it ``#New``; the internal tags in ``INTERNAL_TAGS`` opt a Thing out of both, and out of
``due_for_checkin`` even when it carries a date. The set is written once, in ``db_models``, and the
last test here is what keeps it that way.
"""

import re
from datetime import UTC, date, datetime, timedelta

import pytest

from backend.db_models import (
    BRIEFING_TAG,
    HABIT_TAG,
    IDEA_TAG,
    IMPROVEMENT_LOOP_TAG,
    INTERNAL_TAGS,
    NEW_TAG,
    OBSERVATION_TAG,
    PREFERENCE_TAG,
    SCHEDULED_TASK_TAG,
    USER_TAG,
    Actor,
)
from backend.queries import due_for_checkin, find_things
from backend.service import create_thing
from backend.tests.test_architecture import BACKEND, _backend_sources
from backend.thing_rules import default_checkin_date

TODAY = date(2026, 9, 10)


def _thing(session, title, **fields):
    return create_thing(session, actor=Actor.CLAUDE_INTERACTIVE, title=title, **fields)


# --- The default check-in date ---------------------------------------------


def test_a_capture_with_no_date_is_due_tomorrow_in_london(session):
    before = datetime.now(UTC)
    thing = _thing(session, "bare")
    after = datetime.now(UTC)

    assert thing.checkin_date in {default_checkin_date(before), default_checkin_date(after)}


def test_an_explicit_date_is_kept(session):
    thing = _thing(session, "dated", checkin_date=TODAY)

    assert thing.checkin_date == TODAY


# --- The #New mark ---------------------------------------------------------


def test_a_capture_is_marked_new_beside_its_own_tags(session):
    thing = _thing(session, "tagged", tags=["#Project"])

    assert thing.tags == ["#Project", NEW_TAG]


def test_a_capture_with_an_explicit_date_is_still_marked_new(session):
    thing = _thing(session, "dated", checkin_date=TODAY)

    assert NEW_TAG in thing.tags


def test_a_capture_already_marked_new_is_not_marked_twice(session):
    thing = _thing(session, "already", tags=[NEW_TAG])

    assert thing.tags == [NEW_TAG]


def test_the_callers_tag_list_is_not_mutated(session):
    tags = ["#Project"]

    _thing(session, "tagged", tags=tags)

    assert tags == ["#Project"]


# --- Reli's own records ----------------------------------------------------


@pytest.mark.parametrize("tag", INTERNAL_TAGS)
def test_an_internal_record_gets_neither_the_date_nor_the_mark(session, tag):
    thing = _thing(session, "bookkeeping", tags=[tag])

    assert thing.checkin_date is None
    assert thing.tags == [tag]


@pytest.mark.parametrize("tag", INTERNAL_TAGS)
def test_an_internal_record_is_never_due_even_with_a_date(session, tag):
    _thing(session, "heartbeat", tags=[tag], checkin_date=TODAY)
    _thing(session, "overdue heartbeat", tags=[tag, "#Other"], checkin_date=TODAY - timedelta(days=3))
    _thing(session, "capture", checkin_date=TODAY)

    assert [thing.title for thing in due_for_checkin(session, TODAY)] == ["capture"]


@pytest.mark.parametrize("tag", INTERNAL_TAGS)
def test_an_internal_record_is_still_found_by_its_tag(session, tag):
    """A missed run is a heartbeat left due, seen through ``find_things`` on ``#ScheduledTask``.

    The exclusion belongs to ``due_for_checkin`` alone: the same filter in ``find_things`` would
    hide the heartbeat and, with it, the only signal that a scheduled pass did not run.
    """
    _thing(session, "heartbeat", tags=[tag], checkin_date=TODAY - timedelta(days=1))

    assert [thing.title for thing in find_things(session, tags=[tag])] == ["heartbeat"]


# --- Ideas -----------------------------------------------------------------


def test_an_idea_keeps_the_date_it_was_given(session):
    thing = _thing(session, "idea", tags=[IDEA_TAG], checkin_date=TODAY)

    assert thing.checkin_date == TODAY
    assert thing.tags == [IDEA_TAG]


# --- One definition --------------------------------------------------------


def test_the_internal_tags_are_the_seven_the_requirements_name():
    assert set(INTERNAL_TAGS) == {
        USER_TAG,
        PREFERENCE_TAG,
        OBSERVATION_TAG,
        SCHEDULED_TASK_TAG,
        BRIEFING_TAG,
        HABIT_TAG,
        IMPROVEMENT_LOOP_TAG,
    }
    assert len(INTERNAL_TAGS) == len(set(INTERNAL_TAGS))


@pytest.mark.parametrize("tag", [*INTERNAL_TAGS, NEW_TAG, IDEA_TAG])
def test_each_tag_literal_is_written_once_in_the_backend(tag):
    """Another internal tag must be a one-line change to ``INTERNAL_TAGS``.

    That holds only while every other module reaches the tags through the constants, so the
    literal itself may appear in ``db_models.py`` and nowhere else under ``backend/``.
    """
    pattern = re.compile(rf"[\"']{re.escape(tag)}[\"']")
    offenders = [
        path.relative_to(BACKEND).as_posix()
        for path in _backend_sources()
        if path.name != "db_models.py" and pattern.search(path.read_text())
    ]

    assert offenders == [], f"{tag} is spelled out in {offenders}"
    assert len(pattern.findall((BACKEND / "db_models.py").read_text())) == 1


def test_both_sides_read_the_one_constant():
    """The create-side skip and the read-side exclusion cannot drift if both import the tuple."""
    for module in ("thing_rules.py", "queries.py"):
        assert re.search(r"^\s+INTERNAL_TAGS,$", (BACKEND / module).read_text(), re.MULTILINE), module
