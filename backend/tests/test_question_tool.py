"""Acceptance tests for spec change #1917: questions to the owner go through the client's question tool.

The requirement in ``openspec/specs/assistant-behaviour/spec.md`` binds "the behaviour and every
mode prompt", so each scenario is checked against all five texts a session can receive: what
``get_initial_instructions`` returns and the four MCP prompts. Like ``test_scheduled_prompts.py``,
this can prove only what the text tells a session, so every literal lives at the top and a wording
change fails one obvious place.

Each test is expected to fail until #1919 adds the rule; ``strict`` turns an unexpected pass into a
failure, so the markers come off in the change that makes them pass.
"""

import asyncio

import pytest

from backend.mcp_server import get_initial_instructions, reli_mcp

MODE_PROMPTS = ("capture", "daily-planning", "project-planning", "review")
SURFACES = ("get_initial_instructions", *MODE_PROMPTS)

QUESTION_TOOL = "a question with tappable choices"
NOT_IN_PROSE = "rather than in prose or as a list of open items"
CHOICES = "2 to 4 choices"
RECOMMENDED = "mark the recommended one"
DEFAULT = "state the default"
PREPARED_FIRST = "before the question is asked"
DRAFT = "a draft"
WITHOUT_THE_TOOL = "one question at a time in plain text"

PENDING = pytest.mark.xfail(strict=True, reason="#1919 implements spec change #1917")


def _text(surface):
    if surface == "get_initial_instructions":
        return get_initial_instructions()
    (message,) = asyncio.run(reli_mcp.get_prompt(surface)).messages
    return message.content.text


@PENDING
@pytest.mark.parametrize("surface", SURFACES)
def test_an_unresolved_checkin_is_asked_through_the_question_tool(surface):
    """Scenario: an unresolved check-in in a client with a question tool."""
    text = _text(surface)

    assert QUESTION_TOOL in text
    assert NOT_IN_PROSE in text
    assert CHOICES in text
    assert RECOMMENDED in text
    assert DEFAULT in text


@PENDING
@pytest.mark.parametrize("surface", SURFACES)
def test_a_question_that_needs_a_draft_is_asked_after_the_draft_is_written(surface):
    """Scenario: a question that needs a draft."""
    text = _text(surface)

    assert PREPARED_FIRST in text
    assert DRAFT in text


@PENDING
@pytest.mark.parametrize("surface", SURFACES)
def test_without_a_question_tool_questions_are_asked_one_at_a_time_in_the_same_shape(surface):
    """Scenario: a client without a question tool."""
    text = _text(surface)

    assert WITHOUT_THE_TOOL in text
    assert CHOICES in text
    assert DEFAULT in text
