# Improvement Loop

## Purpose

The learning pass tunes how Reli behaves from the owner's patterns. The improvement loop goes one step further: once a week it turns repeated friction in how the owner uses his tools (Reli, un-reminder, Kindred) into a small number of proposed changes to those tools, sends them to Lachesis as questions for the owner, and later checks whether the changes it proposed did any good. It proposes; it never changes a tool or a spec itself.

## Requirements

### Requirement: The learning pass runs the loop once a week

Once every 7 days, after its usual work, the learning pass SHALL run the improvement loop, keeping the date of its last run in a never-archived Thing tagged "#ImprovementLoop". On the other days it SHALL skip the loop.

#### Scenario: Six days since the last run
- GIVEN the loop last ran 6 days ago
- WHEN the learning pass runs
- THEN it does not run the loop

### Requirement: Friction is measured, not guessed

The loop SHALL measure friction over the last 7 days from what the owner did, not from what he said he would do: questions skipped or deflected in the morning conversation, briefing items carried forward on 3 or more mornings, habits with triggers firing and no completion, journal questions skipped, missed scheduled runs, and Things created by Claude that the owner archived as not worth tracking. Each measure SHALL be stored with its date in the "#ImprovementLoop" Thing's notes, so later runs can compare weeks.

#### Scenario: A week of skipped journal questions
- GIVEN the owner skipped the journal question on 5 of the last 7 mornings
- WHEN the loop runs
- THEN the stored measures for that week record 5 of 7 skipped

### Requirement: At most two proposals a week, each with evidence

The loop SHALL turn only friction seen in at least two separate weeks, or on at least 4 of the last 7 days, into proposals, and SHALL make at most two a week. Each proposal SHALL name the tool it is for, the change in one or two sentences, the evidence as counts, the measure it should move and the target. It SHALL NOT propose a change the owner already rejected, which it checks with Lachesis's answered questions first.

#### Scenario: One-off friction
- GIVEN the owner skipped the habit question once this week
- WHEN the loop runs
- THEN no proposal is made about it

#### Scenario: A rejected idea
- GIVEN the owner answered no to a proposal to shorten the morning conversation
- WHEN the same friction appears again
- THEN the loop does not propose it again

### Requirement: Proposals reach the owner as Lachesis questions

When a Lachesis connector is attached to the session, each proposal SHALL be filed with ask_question of kind improvement in the tool's repository, blocking no issue, with choices to accept, accept with a change, or reject, and a default of reject. The loop SHALL NOT propose a spec change, open an issue or change any tool itself: an accepted proposal becomes a spec change only through the usual Lachesis workflow. When no Lachesis connector is attached, the proposals SHALL go into the briefing's decisions instead.

#### Scenario: A proposal for un-reminder
- GIVEN the loop proposes making un-reminder's level-0 asks smaller
- WHEN it files the proposal
- THEN an improvement question appears in alexsiri7/un-reminder's Lachesis queue with its evidence, measure and target
- AND no spec change or issue is opened

#### Scenario: No Lachesis connector
- GIVEN the learning task has no Lachesis connector
- WHEN the loop makes a proposal
- THEN it appears under the next briefing's decisions

### Requirement: The loop checks its own proposals

For every accepted proposal whose change has shipped, the loop SHALL compare its measure with the target 4 weeks after shipping and record the result in the "#ImprovementLoop" Thing's notes. A proposal that missed its target SHALL be reported once in the briefing's learned list, and the loop SHALL weigh that miss before proposing similar changes.

#### Scenario: A change that worked
- GIVEN an accepted proposal targeted journal skips below 3 of 7
- AND 4 weeks after it shipped skips are 1 of 7
- WHEN the loop runs
- THEN the result is recorded as met
- AND the owner is not told

#### Scenario: A change that did not work
- GIVEN an accepted proposal missed its target 4 weeks after shipping
- WHEN the loop runs
- THEN the briefing's learned list says so once
