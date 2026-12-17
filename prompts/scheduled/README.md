# Scheduled passes

The proactive half of the PA (#1413). Nothing here runs inside Reli: each file is the instructions
for one claude.ai scheduled task with Reli's MCP connector attached — the same `/mcp` an
interactive session uses, through the same Google sign-in. The task itself holds none of this
text. Its prompt is one line asking Reli for it, and the `get_scheduled_instructions` tool serves
the file as the repository holds it (#1506), so editing a file here changes what the next run does
and there is no pasted copy to drift.

## Setting up the tasks

Each claude.ai scheduled task's prompt is the one line below, verbatim:

- Resolution pass:

  > Call get_scheduled_instructions with pass_name "resolution" and follow the result exactly. If the call fails or Reli cannot be reached, stop: do nothing else this run.

- Learning pass:

  > Call get_scheduled_instructions with pass_name "learning" and follow the result exactly. If the call fails or Reli cannot be reached, stop: do nothing else this run.

- Morning conversation:

  > Call get_scheduled_instructions with pass_name "morning" and follow the result exactly. If the call fails or Reli cannot be reached, say plainly that you could not reach Reli this morning, and nothing else.

The line carries the failure behaviour because it is the only thing that survives the failure: a
pass that could not fetch its instructions has nothing to improvise from, and an empty or cheerful
morning message when the service is down is the worst available outcome. Asking for a pass that
does not exist returns the three valid names rather than an error.

**Connectors.** The Reli connector is required on all three tasks. The resolution pass also needs
the user's **Calendar and Gmail connectors attached alongside Reli's** (#1487): a check-in on a
booked flight is settled by the session reading the confirmation itself, not by Reli. That
attachment is a human setup step, and a resolution pass that finds the connectors missing records
that in the briefing rather than resolving nothing. The morning conversation carries the same two:
it reads today's calendar through the Calendar connector before presenting the briefing. It also
takes the user's Kindred connector when they have one, and ends on a question about the previous
day that it saves there as a Kindred entry; without it, that question is not asked. The learning
pass needs neither Calendar nor Gmail. It does need **web search** enabled on its task (#1937):
the weekly improvement loop searches published research for its research-based proposals, and
without web search it makes none. A **Lachesis connector** on the learning pass is optional
(#1934): with it, the improvement loop files its proposals and its experiments' verdicts as
Lachesis improvement questions in the tool's repository; without it, they go into the briefing's
`decisions`. **un-reminder** and **Kindred connectors** on the learning pass are optional too
(#1937): the loop measures habit days through the first and journal questions answered through
the second, and records either as missing, not as zero, when its connector is absent. An
**un-reminder connector** on
the resolution pass is optional (#1926): with it, the pass keeps each habit's trigger counts in
the graph; without it, the pass says nothing about habits.

## The three passes

In this order, each depending on what the one before it wrote:

1. `resolution-pass.md` — overnight. Walks `due_for_checkin`, settles what it can from the
   session's own Calendar and Gmail and from the graph, and writes the day's `#Briefing` Thing
   holding only what it could not settle. Every write is `claude_scheduled`.
2. `learning-pass.md` — overnight, at least half an hour later. Reads the journal since its last
   run with `journal_since`, filtered to `user` and `claude_interactive` so Claude's own unattended
   edits never count as user behaviour, and records what it finds as evidence-linked preferences.
   Appends `learned` and `conflicts` to the briefing. Once a week it also runs the improvement
   loop: it measures the week, and after a 2-week baseline proposes at most two changes to the
   owner's tools, from friction that keeps coming back or from research, and runs the ones he
   accepts as experiments, one at a time; it never changes a tool or a spec, or opens an issue,
   itself. Every write is `claude_scheduled`.
3. `morning-conversation.md` — waking hours. Reads the briefing, turns its decisions and
   unresolved items and a few of the `#New` captures nobody has talked through yet (#1518) into a
   queue of questions ordered by the `scheduling` preferences, archives the briefing, and asks the
   questions one per turn, writing every reply back as it goes (#1640). Each question goes through
   the client's question tool, `AskUserQuestion` in claude.ai, after the bookkeeping it would wait
   on, and one left unanswered ends the run (#1955). An ignored `#Habit` is
   one of those questions, and with Kindred attached the last is how the previous day went
   (#1927). Its own bookkeeping is `claude_scheduled`; every write that encodes something the user
   said is `claude_interactive`.

## What they leave in the graph

- One active Thing per task tagged `#ScheduledTask`, titled `Resolution pass`, `Learning pass` and
  `Morning conversation`. Each run ends by setting its `checkin_date` to tomorrow and `last_run`
  in its notes (the learning pass also keeps `journal_watermark`, the newest journal id it has
  processed, and the morning conversation `question_queue`, the questions it has not yet asked,
  and `asked`, the questions it put to the user over the last 14 days, by date).
  A run that did not complete leaves the Thing due, so a missed run shows up to every
  pass that reads `find_things(tags=["#ScheduledTask"])` and in the web view's tree. It never
  appears in `due_for_checkin`, which leaves Reli's own records out (#1516). Never archive one — an
  archived Thing leaves both, so archiving a heartbeat hides a missed run instead of reporting it.
- One `#Briefing` Thing per morning, titled `Briefing for YYYY-MM-DD` with that date as its
  `checkin_date`, with `unresolved`, `decisions`, `learned` and `conflicts` in its notes and a
  `References` edge to every Thing it mentions. The morning conversation archives it once it has
  been presented.
- One `#Habit` Thing per un-reminder habit, when the resolution pass has an un-reminder connector:
  the counts of completed, opened, later, dismissed and expired triggers for the last 7 and 30
  days in its notes. A habit with no completion in 14 days that keeps firing is listed in the
  briefing's `unresolved`.
- One `#ImprovementLoop` Thing, titled `Improvement loop`, never archived: the date the learning
  pass last ran the improvement loop, the measures and friction it recorded each week, the
  proposals it made, and its experiments — the one running, those waiting and each verdict — in
  its notes.
- `#Observation` Things standing for the journal entries a preference cites, and the `#Preference`
  Things themselves, exactly as an interactive session records them.
- On the captures the morning conversation filled in: a description, notes, a check-in date the
  user gave in place of the default, a `ChildOf` edge from the project they named, and no `#New`
  tag. A capture the user skipped keeps its `#New` and comes back another morning.
- On an ignored habit's Thing, the user's choice in its notes; on a Thing the journal answer
  mentioned, the Kindred entry's id in its notes and none of the entry's text.

How the tasks are scheduled, how a missed run is noticed and what to do when one is: see the
"Scheduled passes" section of the repository's `CLAUDE.md`.
