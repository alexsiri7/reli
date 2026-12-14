"""Acceptance tests for spec change #1935: the improvement loop measures, researches and experiments.

The requirements in ``openspec/specs/improvement-loop/spec.md`` bind the learning pass, so each
scenario is checked against the text that pass's scheduled task receives from
``get_scheduled_instructions``. Like ``test_scheduled_prompts.py``, this can prove only what the
text tells a session, so every literal lives at the top and a wording change fails one obvious
place. The file wraps its lines and the literals do not, so the text is compared with its
whitespace collapsed. The scenarios spec change #1932 wrote — the weekly cadence, the friction
thresholds, the Lachesis question and the no-tool-change boundary — are #1933's acceptance tests;
this file holds the ones #1935 wrote, and the experiment plan #1935 added to #1932's un-reminder
proposal.
"""

import pytest

from backend.db_models import NEW_TAG
from backend.mcp_server import get_scheduled_instructions

LOOP_TAG = "#ImprovementLoop"
WITH_ITS_WEEK = "with its week"

HABIT_DAYS = "at least one completed un-reminder habit"
ANSWER_RATE = "answer rate"
LEFT_TO_A_DEFAULT = "left to a default"
MEDIAN_TIME = "median time to answer"

RECORDED_AS_MISSING = "recorded as missing"
NOT_AS_ZERO = "not as zero"

AFTER_SEVEN_DAYS = "after 7 days"

TWO_WEEKS_FIRST = "at least 2 weeks"
BEFORE_ANY_PROPOSAL = "before making any proposal"
BASELINE = "baseline"

FOUND_AND_OPENED = "found and opened"
EVIDENCE_KINDS = "systematic review, randomised trial, smaller study or expert opinion"
NO_STUDY_BEHIND = "articles with no study behind them"
MEASURED_PROBLEMS = "measured problems"

EXPERIMENT_PLAN = "how the experiment will run"

SINGLE_PERSON = "single-person experiment"
ONE_EXPERIMENT = "one experiment"
AT_A_TIME = "at a time"
UNTIL_JUDGED = "until the first is judged"

MET_TARGET = "met its target"
EITHER_OUTCOME_WORSE = "either outcome got worse"
VERDICTS = "keep, revert or extend"
WITH_THE_NUMBERS = "with the numbers"
ONLY_THROUGH_THAT_QUESTION = "only through that question"

LOOP_PENDING = pytest.mark.xfail(strict=True, reason="#1937 implements spec change #1935")


def _text():
    return " ".join(get_scheduled_instructions("learning").split())


@LOOP_PENDING
def test_the_answer_rate_counts_only_questions_the_owner_answered():
    """Scenario: Answer rate."""
    text = _text()

    assert LOOP_TAG in text
    assert WITH_ITS_WEEK in text
    assert ANSWER_RATE in text
    assert LEFT_TO_A_DEFAULT in text
    assert MEDIAN_TIME in text


@LOOP_PENDING
def test_a_measure_without_its_connector_is_missing_not_zero():
    """Scenario: A week with the un-reminder connector missing."""
    text = _text()

    assert HABIT_DAYS in text
    assert RECORDED_AS_MISSING in text
    assert NOT_AS_ZERO in text


@LOOP_PENDING
def test_a_capture_new_for_over_a_week_is_counted():
    """Scenario: A capture left unsorted."""
    text = _text()

    assert LOOP_TAG in text
    assert NEW_TAG in text
    assert AFTER_SEVEN_DAYS in text


@LOOP_PENDING
def test_the_second_run_records_measures_and_proposes_nothing():
    """Scenario: The second run."""
    text = _text()

    assert TWO_WEEKS_FIRST in text
    assert BEFORE_ANY_PROPOSAL in text
    assert BASELINE in text


@LOOP_PENDING
def test_a_research_based_proposal_cites_its_kind_of_evidence_and_the_measure():
    """Scenario: A research-based proposal."""
    text = _text()

    assert FOUND_AND_OPENED in text
    assert EVIDENCE_KINDS in text
    assert NO_STUDY_BEHIND in text
    assert MEASURED_PROBLEMS in text


@LOOP_PENDING
def test_a_proposal_carries_its_experiment_plan():
    """Scenario: A proposal for un-reminder — the experiment plan."""
    assert EXPERIMENT_PLAN in _text()


@LOOP_PENDING
def test_two_accepted_changes_run_one_experiment_at_a_time():
    """Scenario: Two changes accepted in one week."""
    text = _text()

    assert SINGLE_PERSON in text
    assert ONE_EXPERIMENT in text
    assert AT_A_TIME in text
    assert UNTIL_JUDGED in text


@LOOP_PENDING
def test_an_experiment_that_met_its_target_is_recommended_kept_with_its_numbers():
    """Scenario: A change that worked."""
    text = _text()

    assert MET_TARGET in text
    assert EITHER_OUTCOME_WORSE in text
    assert VERDICTS in text
    assert WITH_THE_NUMBERS in text
    assert ONLY_THROUGH_THAT_QUESTION in text


@LOOP_PENDING
def test_an_experiment_that_hurt_an_outcome_is_recommended_reverted():
    """Scenario: A change that hurt an outcome."""
    text = _text()

    assert EITHER_OUTCOME_WORSE in text
    assert VERDICTS in text
