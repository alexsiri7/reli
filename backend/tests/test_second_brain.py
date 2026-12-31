"""Acceptance tests for spec change #1946: ideas as Things, search by meaning, and resurfacing.

The two assistant-behaviour requirements bind what a session is told, so their scenarios are
checked against the text ``get_initial_instructions`` serves. Like ``test_scheduled_prompts.py``,
that can prove only what the text tells a session, so every literal lives at the top and a wording
change fails one obvious place; the text wraps its lines and the literals do not, so it is compared
with its whitespace collapsed. The standing-queries and things-graph scenarios bind the graph, so
they go through the MCP tools a session calls; the search is reached through ``call_tool`` so its
structured output is what is read.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from backend.db_models import BRIEFING_TAG, IDEA_TAG
from backend.mcp_server import create_thing, get_initial_instructions, reli_mcp, stale

SEARCH_TOOL = "search_things"

KEPT_UNASKED = f"save it in the same turn as a Thing tagged `{IDEA_TAG}`, without asking first"
TOLD_WHAT_WAS_KEPT = "tell them in one line what you kept"
OWN_WORDS = "Title it in their own words"
FULLER_THOUGHT = "fuller thought goes in `description`"
SOURCE_IN_URLS = "the source in `urls`"
CONTEXT_EDGE = "a `ChildOf` or `RelatedTo` edge links it to any project or person"
SEARCH_FIRST = "search for the same idea"
UPDATE_INSTEAD = "update that Thing instead"
ONLY_THE_USERS_IDEAS = (
    "Only the user's ideas are kept: passing remarks, your own suggestions and facts the user did not adopt are not."
)

ARCHIVED_INCLUDED = "archived ones included"
AT_MOST_TWO = "at most two"
WITH_ITS_DATE = "with its date"
WHY_RELATED = "why it seems related"
ONLY_CLEARLY_RELATED = "Bring back only what is clearly related and not already in the conversation"
SILENT_ON_LOOSELY_RELATED = "Say nothing about loosely related Things"
NOT_AGAIN = "A Thing you already resurfaced in this conversation is not brought back again in it."
CONFIRMED_LINK = (
    "When the user agrees a resurfaced Thing is related, or uses it, link the two with a `RelatedTo` edge "
    "carrying a sentence of context"
)


def _text():
    return " ".join(get_initial_instructions().split())


def _section(title):
    """One section of the default behaviour, so a phrase used elsewhere cannot satisfy the check."""
    body = get_initial_instructions().split(f"\n## {title}\n", 1)[1]
    return " ".join(body.split("\n## ", 1)[0].split())


def _search(**arguments):
    """The titles ``search_things`` returns, most relevant first."""
    result = asyncio.run(reli_mcp.call_tool(SEARCH_TOOL, arguments))
    return [found["thing"]["title"] for found in result.structured_content["result"]]


# --- assistant-behaviour: the default behaviour ----------------------------


def test_the_default_behaviour_covers_ideas_and_resurfacing():
    """Scenario: An ordinary conversation, as #1946 widened it to ideas and resurfacing."""
    text = _text()

    assert IDEA_TAG in text
    assert SEARCH_TOOL in text


# --- assistant-behaviour: Ideas are kept as they come up -------------------


def test_an_idea_in_the_middle_of_another_topic_is_kept_and_reported_in_one_line():
    """Scenario: An idea in the middle of another topic."""
    section = _section("Ideas")

    assert KEPT_UNASKED in section
    assert TOLD_WHAT_WAS_KEPT in section
    assert OWN_WORDS in section


def test_an_idea_from_an_article_holds_its_link_and_its_project():
    """Scenario: An idea from an article."""
    text = _text()

    assert IDEA_TAG in text
    assert OWN_WORDS in text
    assert FULLER_THOUGHT in text
    assert SOURCE_IN_URLS in text
    assert CONTEXT_EDGE in text


def test_the_same_idea_again_updates_the_thing_it_already_has():
    """Scenario: The same idea again."""
    text = _text()

    assert IDEA_TAG in text
    assert SEARCH_FIRST in text
    assert UPDATE_INSTEAD in text


def test_claudes_own_suggestion_is_not_kept_as_an_idea():
    """Scenario: Claude's own suggestion."""
    section = _section("Ideas")

    assert ONLY_THE_USERS_IDEAS in section


# --- assistant-behaviour: Related Things are resurfaced when they matter ---


def test_an_old_idea_is_brought_back_in_one_line_with_its_date_and_why():
    """Scenario: An old idea meets a new one."""
    text = _text()

    assert SEARCH_TOOL in text
    assert ARCHIVED_INCLUDED in text
    assert AT_MOST_TWO in text
    assert WITH_ITS_DATE in text
    assert WHY_RELATED in text


def test_loosely_related_things_are_not_mentioned():
    """Scenario: Nothing clearly related."""
    section = _section("Resurfacing")

    assert ONLY_CLEARLY_RELATED in section
    assert SILENT_ON_LOOSELY_RELATED in section


def test_a_thing_already_resurfaced_is_not_brought_back_again():
    """Requirement: a Thing already resurfaced in the conversation is not brought back in it."""
    section = _section("Resurfacing")

    assert NOT_AGAIN in section


def test_a_confirmed_link_is_a_related_to_edge_with_a_sentence_of_context():
    """Scenario: Owner confirms the link."""
    section = _section("Resurfacing")

    assert CONFIRMED_LINK in section


# --- standing-queries: What has gone stale ---------------------------------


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


def test_a_search_in_different_words_finds_the_same_idea(tools):
    """Scenario: Different words, same idea."""
    create_thing(actor="claude_interactive", title="Pet game where the creatures learn from you", tags=[IDEA_TAG])

    assert "Pet game where the creatures learn from you" in _search(query="AI characters that adapt to the player")


def test_a_thing_just_captured_is_returned(tools):
    """Scenario: A Thing just captured. Searched at once, which is inside the minute the spec allows."""
    create_thing(actor="claude_interactive", title="Book the Lisbon flat")

    assert "Book the Lisbon flat" in _search(query="Lisbon flat")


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


def test_an_idea_gets_neither_the_default_date_nor_the_new_mark(tools):
    """Scenario: An idea."""
    idea = create_thing(actor="claude_interactive", title="music-driven city moods", tags=[IDEA_TAG])

    assert idea["checkin_date"] is None
    assert idea["tags"] == [IDEA_TAG]
