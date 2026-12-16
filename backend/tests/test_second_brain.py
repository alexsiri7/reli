"""Acceptance tests for spec change #1946: ideas as Things, search by meaning, and resurfacing.

The two assistant-behaviour requirements bind what a session is told, so their scenarios are
checked against the text ``get_initial_instructions`` serves. Like ``test_scheduled_prompts.py``,
that can prove only what the text tells a session, so every literal lives at the top and a wording
change fails one obvious place; the text wraps its lines and the literals do not, so it is compared
with its whitespace collapsed. The standing-queries and things-graph scenarios bind the graph, so
they go through the MCP tools a session calls. The search tool does not exist yet and is reached
through ``call_tool`` by name, so this file imports nothing #1948 has still to write.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from backend.db_models import BRIEFING_TAG
from backend.mcp_server import create_thing, get_initial_instructions, reli_mcp, stale

IDEA_TAG = "#Idea"
SEARCH_TOOL = "search_things"

SAME_TURN = "in the same turn"
WITHOUT_ASKING = "without asking first"
OWN_WORDS = "own words"
ONE_LINE = "in one line"
SEARCH_FIRST = "search for the same idea"
UPDATE_INSTEAD = "update that Thing instead"
PASSING_REMARKS = "passing remarks"
OWN_SUGGESTIONS = "own suggestions"
NOT_ADOPTED = "did not adopt"

ARCHIVED_INCLUDED = "archived ones included"
AT_MOST_TWO = "at most two"
WITH_ITS_DATE = "with its date"
WHY_RELATED = "why it seems related"
CLEARLY_RELATED = "clearly related"
LOOSELY_RELATED = "loosely related"
NOT_AGAIN = "already resurfaced"
RELATED_TO = "RelatedTo"
SENTENCE_OF_CONTEXT = "a sentence of context"

IDEAS_PENDING = pytest.mark.xfail(strict=True, reason="#1950 implements spec change #1946")
SEARCH_PENDING = pytest.mark.xfail(strict=True, reason="#1948 implements spec change #1946")
CAPTURE_PENDING = pytest.mark.xfail(strict=True, reason="#1949 implements spec change #1946")


def _text():
    return " ".join(get_initial_instructions().split())


def _search(**arguments):
    """The titles ``search_things`` returns, most relevant first."""
    result = asyncio.run(reli_mcp.call_tool(SEARCH_TOOL, arguments))
    return [found["thing"]["title"] for found in result.structured_content["result"]]


# --- assistant-behaviour: the default behaviour ----------------------------


@IDEAS_PENDING
def test_the_default_behaviour_covers_ideas_and_resurfacing():
    """Scenario: An ordinary conversation, as #1946 widened it to ideas and resurfacing."""
    text = _text()

    assert IDEA_TAG in text
    assert SEARCH_TOOL in text


# --- assistant-behaviour: Ideas are kept as they come up -------------------


@IDEAS_PENDING
def test_an_idea_in_the_middle_of_another_topic_is_kept_and_reported_in_one_line():
    """Scenario: An idea in the middle of another topic."""
    text = _text()

    assert IDEA_TAG in text
    assert SAME_TURN in text
    assert WITHOUT_ASKING in text
    assert OWN_WORDS in text
    assert ONE_LINE in text


@IDEAS_PENDING
def test_the_same_idea_again_updates_the_thing_it_already_has():
    """Scenario: The same idea again."""
    text = _text()

    assert IDEA_TAG in text
    assert SEARCH_FIRST in text
    assert UPDATE_INSTEAD in text


@IDEAS_PENDING
def test_claudes_own_suggestion_is_not_kept_as_an_idea():
    """Scenario: Claude's own suggestion."""
    text = _text()

    assert IDEA_TAG in text
    assert PASSING_REMARKS in text
    assert OWN_SUGGESTIONS in text
    assert NOT_ADOPTED in text


# --- assistant-behaviour: Related Things are resurfaced when they matter ---


@IDEAS_PENDING
def test_an_old_idea_is_brought_back_in_one_line_with_its_date_and_why():
    """Scenario: An old idea meets a new one."""
    text = _text()

    assert SEARCH_TOOL in text
    assert ARCHIVED_INCLUDED in text
    assert AT_MOST_TWO in text
    assert WITH_ITS_DATE in text
    assert WHY_RELATED in text


@IDEAS_PENDING
def test_loosely_related_things_are_not_mentioned():
    """Scenario: Nothing clearly related."""
    text = _text()

    assert SEARCH_TOOL in text
    assert CLEARLY_RELATED in text
    assert LOOSELY_RELATED in text


@IDEAS_PENDING
def test_a_thing_already_resurfaced_is_not_brought_back_again():
    """Requirement: a Thing already resurfaced in the conversation is not brought back in it."""
    text = _text()

    assert SEARCH_TOOL in text
    assert NOT_AGAIN in text


@IDEAS_PENDING
def test_a_confirmed_link_is_a_related_to_edge_with_a_sentence_of_context():
    """Scenario: Owner confirms the link."""
    text = _text()

    assert SEARCH_TOOL in text
    assert RELATED_TO in text
    assert SENTENCE_OF_CONTEXT in text


# --- standing-queries: What has gone stale ---------------------------------


@SEARCH_PENDING
def test_an_old_idea_is_not_stale(tools):
    """Scenario: An old idea."""
    idea = create_thing(actor="claude_interactive", title="music-driven city moods", tags=[IDEA_TAG])
    errand = create_thing(actor="claude_interactive", title="renew passport")
    for thing in (idea, errand):
        tools.execute(
            text("UPDATE things SET updated_at = :ts WHERE id = :id"),
            {"ts": datetime.now(UTC) - timedelta(days=90), "id": uuid.UUID(thing["id"])},
        )
    tools.commit()

    assert [t["title"] for t in stale()] == ["renew passport"]


# --- standing-queries: Search by meaning -----------------------------------


@SEARCH_PENDING
def test_a_search_in_different_words_finds_the_same_idea(tools):
    """Scenario: Different words, same idea."""
    create_thing(actor="claude_interactive", title="Pet game where the creatures learn from you", tags=[IDEA_TAG])

    assert "Pet game where the creatures learn from you" in _search(query="AI characters that adapt to the player")


@SEARCH_PENDING
def test_a_thing_just_captured_is_returned(tools):
    """Scenario: A Thing just captured. Searched at once, which is inside the minute the spec allows."""
    create_thing(actor="claude_interactive", title="Book the Lisbon flat")

    assert "Book the Lisbon flat" in _search(query="Lisbon flat")


@SEARCH_PENDING
def test_a_briefing_is_left_out_of_an_untagged_search(tools):
    """Scenario: Bookkeeping stays out."""
    create_thing(
        actor="claude_scheduled",
        title="Briefing for Tuesday",
        description="The Lisbon trip needs its flights booked this week.",
        tags=[BRIEFING_TAG],
    )
    create_thing(actor="claude_interactive", title="Lisbon trip")

    found = _search(query="Lisbon")

    assert "Lisbon trip" in found
    assert "Briefing for Tuesday" not in found


# --- things-graph: A capture is dated and marked for discussion ------------


@CAPTURE_PENDING
def test_an_idea_gets_neither_the_default_date_nor_the_new_mark(tools):
    """Scenario: An idea."""
    idea = create_thing(actor="claude_interactive", title="music-driven city moods", tags=[IDEA_TAG])

    assert idea["checkin_date"] is None
    assert idea["tags"] == [IDEA_TAG]
