# Improvement Loop

## Purpose

The learning pass tunes how Reli behaves from the owner's patterns. The improvement loop goes further: once a week it measures how well the owner's tools (Reli, un-reminder, Kindred) are actually working for him, proposes changes drawn from his own data and from ADHD research, sends them to Lachesis as questions for the owner, and runs accepted changes as personal experiments judged against a baseline. It proposes and measures; it never changes a tool or a spec itself.

## Requirements

### Requirement: The learning pass runs the loop once a week

Once every 7 days, after its usual work, the learning pass SHALL run the improvement loop, keeping the date of its last run in a never-archived Thing tagged "#ImprovementLoop". On the other days it SHALL skip the loop.

#### Scenario: Six days since the last run
- GIVEN the loop last ran 6 days ago
- WHEN the learning pass runs
- THEN it does not run the loop

### Requirement: Outcomes and friction are measured, not guessed

The loop SHALL measure each week from what the owner did, not from what he said he would do, and SHALL store every measure with its week in the "#ImprovementLoop" Thing's notes. It SHALL measure two outcomes: the number of days in the week with at least one completed un-reminder habit, and the share of questions put to the owner (morning conversation and Lachesis) that he answered himself rather than leaving to a default or skipping, with the median time to answer.

#### Scenario: Answer rate
- GIVEN 20 questions were put to the owner this week and he answered 15, with 5 left to their defaults
- WHEN the loop measures the week
- THEN the answer rate is recorded as 75%, with the median time to answer

### Requirement: A missing source is not a zero

A measure whose source is not attached SHALL be recorded as missing, not as zero.

#### Scenario: A week with the un-reminder connector missing
- GIVEN the un-reminder connector was not attached this week
- WHEN the loop measures the week
- THEN habit completion days are recorded as missing
- AND not as zero

### Requirement: Supporting signals are measured beside the outcomes

Each week the loop SHALL also measure supporting signals: captures still "#New" after 7 days, briefing items carried forward on 3 or more mornings, habits firing with no completion, journal questions answered, missed scheduled runs, and Things Claude created that the owner archived as not worth tracking.

#### Scenario: A capture left unsorted
- GIVEN a capture has been "#New" for 8 days
- WHEN the loop measures the week
- THEN it is counted among the captures still "#New" after 7 days

### Requirement: A baseline comes first

The loop SHALL record measures for at least 2 weeks before making any proposal, and SHALL keep the latest 4 weeks without any running experiment as the baseline against which experiments are judged.

#### Scenario: The second run
- GIVEN the loop has run once
- WHEN it runs the second time
- THEN it records measures and makes no proposal

### Requirement: Proposals come from the owner's data and from research

The loop SHALL draw proposals from two sources: friction seen in at least two separate weeks or on at least 4 of the last 7 days, and published research on ADHD and on behaviour change in adults. The loop SHALL make at most two proposals a week, at most one of them research-based, and SHALL NOT propose a change the owner already rejected, checked first against Lachesis's answered questions.

#### Scenario: One-off friction
- GIVEN the owner skipped the habit question once this week
- WHEN the loop runs
- THEN no proposal is made about it

#### Scenario: A rejected idea
- GIVEN the owner answered no to a proposal to shorten the morning conversation
- WHEN the same friction appears again
- THEN the loop does not propose it again

### Requirement: A research-based proposal names its evidence

A research-based proposal SHALL cite the source the loop found and opened, say what kind of evidence it is (systematic review, randomised trial, smaller study or expert opinion), prefer reviews and trials, and say which of the owner's measured problems it addresses. Popular articles with no study behind them SHALL NOT be used as evidence.

#### Scenario: A research-based proposal
- GIVEN captures stay "#New" for weeks
- AND the loop finds a randomised trial on a technique for starting tasks
- WHEN it proposes trying that technique
- THEN the proposal cites the trial, calls it a randomised trial, and names the #New measure it should move

### Requirement: Proposals reach the owner as Lachesis questions

Each proposal SHALL name the tool it is for, the change in one or two sentences, the evidence, the measure it should move, the target and how the experiment will run. When a Lachesis connector is attached, each proposal SHALL be filed with ask_question of kind improvement in the tool's repository, blocking no issue, with choices to accept, accept with a change, or reject, and a default of reject.

#### Scenario: A proposal for un-reminder
- GIVEN the loop proposes making un-reminder's level-0 asks smaller
- WHEN it files the proposal
- THEN an improvement question appears in alexsiri7/un-reminder's Lachesis queue with its evidence, measure, target and experiment plan
- AND no spec change or issue is opened

### Requirement: Without Lachesis, proposals go into the briefing

When no Lachesis connector is attached, the proposals SHALL go into the briefing's decisions instead.

#### Scenario: No Lachesis connector
- GIVEN the learning task has no Lachesis connector
- WHEN the loop makes a proposal
- THEN it appears under the next briefing's decisions

### Requirement: The loop proposes and never changes a tool itself

The loop SHALL NOT propose a spec change, open an issue or change any tool itself: an accepted proposal becomes a spec change only through the usual Lachesis workflow.

#### Scenario: An accepted proposal
- GIVEN the owner accepts a proposal to change Reli's morning conversation
- WHEN the loop next runs
- THEN it opens no issue and edits no spec or tool
- AND the change reaches the spec only through the Lachesis workflow

### Requirement: Accepted changes run as personal experiments

An accepted change SHALL be run as a single-person experiment: where the change can be switched on and off, it alternates on and off for at least two weeks each, twice; otherwise it is compared with the baseline over at least 4 weeks. At most one experiment SHALL run at a time, so that results can be told apart. The loop SHALL judge it on its own measure and SHALL also check that neither outcome measure got worse.

#### Scenario: Two changes accepted in one week
- GIVEN the owner accepts two proposals in the same week
- WHEN they ship
- THEN only one experiment runs
- AND the other waits until the first is judged

### Requirement: The loop judges its own experiments

When an experiment ends, the loop SHALL record whether it met its target and whether either outcome got worse, and SHALL file the verdict to keep, revert or extend once as a Lachesis improvement question in the tool's repository, with the numbers. A change that missed its target SHALL be weighed before proposing similar changes. The owner SHALL hear about a result only through that question.

#### Scenario: A change that worked
- GIVEN an experiment targeted journal answers on 5 of 7 days and reached 6 of 7, with neither outcome worse
- WHEN it ends
- THEN the loop files a question recommending to keep it, with those numbers

#### Scenario: A change that hurt an outcome
- GIVEN an experiment met its own target but the answer rate fell from 75% to 50%
- WHEN it ends
- THEN the question recommends reverting it and says why
