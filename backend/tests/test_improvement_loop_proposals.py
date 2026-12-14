"""Acceptance tests for spec change #1932: the learning pass proposes improvements once a week.

The requirements in ``openspec/specs/improvement-loop/spec.md`` bind the learning pass, so each
scenario is checked against the text that pass's scheduled task receives from
``get_scheduled_instructions``. Like ``test_scheduled_prompts.py``, this can prove only what the
text tells a session, so every literal lives at the top and a wording change fails one obvious
place. The file wraps its lines and the literals do not, so the text is compared with its
whitespace collapsed. Spec change #1935 added the outcome measures, the baseline, research-based
proposals and experiments, and rewrote parts of #1932's requirements; those are tested by #1936's
acceptance tests, not here.
"""

from backend import db_models
from backend.mcp_server import get_scheduled_instructions

LOOP_TAG = "#ImprovementLoop"
WEEKLY = "every 7 days"
SKIP_LOOP = "skip the loop"

TWO_WEEKS = "at least two separate weeks"
FOUR_OF_SEVEN = "at least 4 of the last 7 days"
AT_MOST_TWO = "at most two"
ALREADY_REJECTED = "already rejected"
ANSWERED_QUESTIONS = "answered questions"

LACHESIS = "Lachesis"
ASK_QUESTION = "ask_question"
KIND_IMPROVEMENT = "kind improvement"
TOOL_REPOSITORY = "tool's repository"
UNREMINDER_REPO = "alexsiri7/un-reminder"
BLOCKING_NO_ISSUE = "blocking no issue"
CHOICES = "accept, accept with a change, or reject"
DEFAULT_REJECT = "default of reject"
EVIDENCE = "evidence"
MEASURE = "the measure it should move"
TARGET = "the target"

NO_LACHESIS = "no Lachesis connector"
DECISIONS = "decisions"
OWN_RECORD = "notes.proposals"
ALREADY_LISTED = "never propose a change already listed there"

SPEC_CHANGE = "spec change"
OPEN_AN_ISSUE = "open an issue"
CHANGE_ANY_TOOL = "change any tool"
ACCEPTED_PROPOSAL = "accepted proposal"
LACHESIS_WORKFLOW = "Lachesis workflow"


def _text():
    return " ".join(get_scheduled_instructions("learning").split())


def test_the_loop_is_skipped_until_seven_days_have_passed():
    """Scenario: Six days since the last run."""
    text = _text()

    assert LOOP_TAG in text
    assert WEEKLY in text
    assert SKIP_LOOP in text


def test_the_prompt_writes_the_loop_tag_the_module_defines():
    """``INTERNAL_TAGS`` keeps the loop's Thing undated and off ``due_for_checkin`` by this literal,
    so the prompt must tag it with the constant the code holds."""
    assert LOOP_TAG == db_models.IMPROVEMENT_LOOP_TAG


def test_friction_seen_once_makes_no_proposal():
    """Scenario: One-off friction."""
    text = _text()

    assert LOOP_TAG in text
    assert TWO_WEEKS in text
    assert FOUR_OF_SEVEN in text
    assert AT_MOST_TWO in text


def test_a_rejected_proposal_is_not_proposed_again():
    """Scenario: A rejected idea."""
    text = _text()

    assert LACHESIS in text
    assert ALREADY_REJECTED in text
    assert ANSWERED_QUESTIONS in text


def test_a_proposal_is_filed_as_a_lachesis_improvement_question():
    """Scenario: A proposal for un-reminder."""
    text = _text()

    assert ASK_QUESTION in text
    assert KIND_IMPROVEMENT in text
    assert TOOL_REPOSITORY in text
    assert UNREMINDER_REPO in text
    assert BLOCKING_NO_ISSUE in text
    assert CHOICES in text
    assert DEFAULT_REJECT in text
    # The THEN's "experiment plan" is #1935's addition, asserted by #1936's tests.
    assert EVIDENCE in text
    assert MEASURE in text
    assert TARGET in text
    assert SPEC_CHANGE in text
    assert OPEN_AN_ISSUE in text


def test_without_lachesis_proposals_go_into_the_briefing_decisions():
    """Scenario: No Lachesis connector."""
    text = _text()

    assert NO_LACHESIS in text
    assert DECISIONS in text


def test_without_lachesis_a_rejected_proposal_is_not_proposed_again():
    """Scenario: A rejected idea, when no Lachesis connector holds the owner's answers."""
    text = _text()

    assert OWN_RECORD in text
    assert ALREADY_LISTED in text


def test_an_accepted_proposal_changes_no_tool_and_opens_no_issue():
    """Scenario: An accepted proposal."""
    text = _text()

    assert ACCEPTED_PROPOSAL in text
    assert SPEC_CHANGE in text
    assert OPEN_AN_ISSUE in text
    assert CHANGE_ANY_TOOL in text
    assert LACHESIS_WORKFLOW in text
