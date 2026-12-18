"""Acceptance tests for spec change #1924: the morning brings in un-reminder outcomes and a Kindred question.

The three requirements in ``openspec/specs/scheduled-passes/spec.md`` bind the resolution pass and
the morning conversation, so each scenario is checked against the text that pass's scheduled task
receives from ``get_scheduled_instructions``. Like ``test_scheduled_prompts.py``, this can prove
only what the text tells a session, so every literal lives at the top and a wording change fails
one obvious place. The files wrap their lines and the literals do not, so the text is compared
with its whitespace collapsed.
"""

from backend.mcp_server import get_scheduled_instructions

HABIT_TAG = "#Habit"
UNREMINDER = "un-reminder"
OUTCOMES = "completed, opened, later, dismissed and expired"
WINDOWS = "last 7 and 30 days"
IGNORED = "no completion in 14 days"
LISTED_ONCE = "once, with those counts"
SILENT_WITHOUT_CONNECTOR = "say nothing about habits anywhere"
READ_ONLY = "never change, pause or complete anything in un-reminder"
COUNTS_REPLACED = "replacing the previous counts rather than added to them"
OTHER_NOTES_KEPT = "every other key on them stays"

HABIT_CHOICES = "keeping it, making its ask smaller, changing when it fires, or pausing it"
COUNTS_IN_ONE_LINE = "the counts beyond one line"
SWITCH_OFF = "switch it off in un-reminder"
UNREMINDER_UNTOUCHED = "anything in un-reminder"
INTERACTIVE = 'actor="claude_interactive"'

KINDRED = "Kindred"
JOURNAL_QUESTION = "how the previous day went"
GROUNDED = "ground it in something you already know from this session"
NO_MOOD_SCALE = "Never a mood scale"
VARIED = "Vary the angle from one morning to the next"
ONE_FOLLOW_UP = "one follow-up question is allowed, and then no more"
OWN_WORDS = "own words"
ADDING_NOTHING = "adding nothing"
ENTRY_ID = "entry's id"
NOT_COPIED = "copied into Reli"
NOTHING_SAVED = "nothing is saved"
NOT_ASKED_AGAIN = "asked again that day"


def _text(pass_name):
    return " ".join(get_scheduled_instructions(pass_name).split())


def test_without_an_unreminder_connector_the_briefing_says_nothing_about_habits():
    """Scenario: No un-reminder connector."""
    assert SILENT_WITHOUT_CONNECTOR in _text("resolution")


def test_the_resolution_pass_reads_unreminder_read_only():
    """Requirement: The resolution pass reads un-reminder outcomes, read-only."""
    assert READ_ONLY in _text("resolution")


def test_each_night_the_habit_counts_replace_the_previous_ones():
    """Requirement: a habit's 7- and 30-day counts are a rolling window, never an accumulation."""
    assert COUNTS_REPLACED in _text("resolution")


def test_the_habit_counts_leave_the_rest_of_the_notes_in_place():
    """Requirement: a later write-back to a habit's Thing survives the next night's counts."""
    assert OTHER_NOTES_KEPT in _text("resolution")


def test_an_ignored_habit_keeps_its_counts_and_is_listed_once_as_unresolved():
    """Scenario: A habit being ignored."""
    text = _text("resolution")

    assert UNREMINDER in text
    assert HABIT_TAG in text
    assert OUTCOMES in text
    assert WINDOWS in text
    assert IGNORED in text
    assert LISTED_ONCE in text


def test_a_habit_going_well_has_its_counts_updated_and_stays_out_of_the_briefing():
    """Scenario: A habit going well."""
    text = _text("resolution")

    assert HABIT_TAG in text
    assert OUTCOMES in text
    assert WINDOWS in text
    assert IGNORED in text


def test_pausing_an_ignored_habit_is_written_back_and_switched_off_in_unreminder():
    """Scenario: Pausing a habit."""
    text = _text("morning")

    assert HABIT_TAG in text
    assert HABIT_CHOICES in text
    assert COUNTS_IN_ONE_LINE in text
    assert INTERACTIVE in text
    assert SWITCH_OFF in text
    assert UNREMINDER_UNTOUCHED in text


def test_a_one_line_answer_is_saved_to_kindred_and_linked_by_id():
    """Scenario: A one-line answer."""
    text = _text("morning")

    assert KINDRED in text
    assert JOURNAL_QUESTION in text
    assert OWN_WORDS in text
    assert ADDING_NOTHING in text
    assert ENTRY_ID in text
    assert NOT_COPIED in text


def test_the_journal_question_is_grounded_in_yesterday_and_not_a_mood_scale():
    """Scenario: Grounded in yesterday."""
    text = _text("morning")

    assert JOURNAL_QUESTION in text
    assert GROUNDED in text
    assert NO_MOOD_SCALE in text
    assert VARIED in text
    assert ONE_FOLLOW_UP in text


def test_a_skipped_journal_question_saves_nothing():
    """Scenario: Skipped."""
    text = _text("morning")

    assert KINDRED in text
    assert JOURNAL_QUESTION in text
    assert NOTHING_SAVED in text
    assert NOT_ASKED_AGAIN in text
