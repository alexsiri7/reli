# Things Graph

## Purpose

Everything worth remembering about the owner's life is a Thing — tasks and obligations, but also ideas, notes, links and insights — and the meaning of a Thing lives in its tags and its typed relationships rather than in a type column. The graph is the memory a Claude session starts from, so it must be shaped for querying and must never lose anything.

## Requirements

### Requirement: A Thing is the universal entity

A Thing SHALL carry a title, an optional description, notes as a mapping of slug to markdown, tags, urls as a mapping of name to URL, an optional check-in date, a priority, an active flag and creation and update times. There SHALL be no type column and no user identifier; what a Thing is SHALL be expressed only through its tags and relationships.

#### Scenario: Capturing a person
- GIVEN a session that wants to remember a contact
- WHEN it creates a Thing titled "Tom" tagged "#Person"
- THEN the Thing is stored with that title and tag
- AND no type field is required or accepted

### Requirement: Relationships are typed and directed

Two Things SHALL be linked only by one of five relationship types: ChildOf, Blocks, RelatedTo, EvidenceFor and References. Each edge SHALL carry an optional sentence of context. Direction SHALL be read per type: for ChildOf the source is the parent and the target the child; for Blocks the source is the blocked Thing and the target its blocker; for EvidenceFor the source is the evidence and the target what it supports.

#### Scenario: Recording a blocker
- GIVEN Things "Book flights" and "Renew passport"
- WHEN a Blocks edge is created from "Book flights" to "Renew passport"
- THEN "Book flights" is the blocked Thing

### Requirement: Evidence between a pair is recorded once

A second EvidenceFor edge between the same pair SHALL be refused, naming the edge that already exists.

#### Scenario: Duplicate evidence refused
- GIVEN an EvidenceFor edge from an observation to a preference
- WHEN the same edge is created again
- THEN the request is refused and names the existing edge

### Requirement: Every write is bounded

A write exceeding a ceiling SHALL be refused whole, before anything is stored or journalled, naming the field and its ceiling. The ceilings SHALL be: title 500 characters; description 100,000 characters; notes and urls 100,000 bytes each as stored; 100 tags of 100 characters each; relationship context 2,000 characters; preference scope 100 characters. A priority SHALL be finite. Every urls value SHALL be an absolute http or https URL with a host, as a URL parser reads it.

#### Scenario: A pasted document as a title
- GIVEN a session creating a Thing
- WHEN the title it passes is 10,000 characters long
- THEN the write is refused naming the title and its 500-character ceiling
- AND no Thing and no journal entry is written

#### Scenario: A script as a link
- GIVEN a session creating or updating a Thing
- WHEN a urls value it passes is `javascript:alert(1)`, a `data:` URL or a relative path
- THEN the write is refused naming the urls key
- AND no Thing and no journal entry is written

### Requirement: An update is bounded only on the fields it sets

An update SHALL be checked against the ceilings only on the fields it sets, so a Thing stored before a ceiling existed stays updatable through its other fields.

#### Scenario: Adding a tag to an old Thing
- GIVEN a Thing whose stored title predates the ceiling and exceeds it
- WHEN it is updated with new tags only
- THEN the update succeeds

### Requirement: Hierarchy is a ChildOf relationship and nothing else

The graph SHALL express hierarchy only through ChildOf edges. There SHALL be no parent field on a Thing.

#### Scenario: Placing a task in a project
- GIVEN a project Thing and a task Thing
- WHEN a ChildOf edge is created from the project to the task
- THEN the task appears among the project's children

### Requirement: No Thing is its own ancestor

An edge from a Thing to itself SHALL be refused for every relationship type, and a ChildOf edge SHALL be refused when its target already reaches its source through ChildOf, so no Thing ever drops out of the tree by sitting in a cycle. The refusal SHALL hold for writes made concurrently, and SHALL write nothing and journal nothing.

#### Scenario: Closing a cycle
- GIVEN a ChildOf edge from "Move house" to "Pack books"
- WHEN a ChildOf edge from "Pack books" to "Move house" is created
- THEN the request is refused
- AND both Things stay in the tree

### Requirement: Nothing is hard-deleted

A Thing SHALL be retired by archiving, which sets it inactive and leaves it and its edges readable. There SHALL be no hard delete of a Thing reachable from outside the service. An edge MAY be removed; both Things it joined SHALL remain.

#### Scenario: Archiving a finished task
- GIVEN an active Thing with two edges
- WHEN it is archived
- THEN it drops out of every standing question and the default listing
- AND reading it by id still returns it with both edges

### Requirement: Updates replace, never merge

Updating a Thing SHALL replace each field given with the value given and leave every field not given untouched. Tags, notes and urls given SHALL replace the whole stored value.

#### Scenario: Adding a tag requires the union
- GIVEN a Thing tagged "#Travel" and "#New"
- WHEN it is updated with tags ["#NeedsInput"]
- THEN its tags are exactly ["#NeedsInput"]

### Requirement: An update can refuse to overwrite a newer change

An update MAY name the update time of the Thing it was based on. When the Thing has changed since, the update SHALL be refused, telling the caller to read the Thing again, and SHALL write nothing and journal nothing. An update that names no time SHALL be applied to the Thing as it stands.

#### Scenario: Another session wrote in between
- GIVEN a session read a Thing and another session then updated it
- WHEN the first session updates it, naming the update time it read
- THEN the update is refused
- AND the other session's change is kept and no journal entry is written

### Requirement: A capture is dated and marked for discussion

A Thing created without a check-in date SHALL be given tomorrow's date in Europe/London; a date passed explicitly SHALL be kept. A newly created Thing SHALL be tagged "#New", meaning not yet talked through with the owner.

#### Scenario: Bare capture on the go
- GIVEN it is Monday in Europe/London
- WHEN a Thing titled "Fridge" is created with no check-in date
- THEN its check-in date is Tuesday
- AND it is tagged "#New"

### Requirement: Reli's own records and ideas are not followed up

Reli's own records — the "#User" anchor, preferences, observations, heartbeats, briefings, habits and the improvement loop — and Things tagged "#Idea" SHALL receive neither the default date nor the "#New" mark, since an idea is kept, not followed up. After the one-off backfill, no active Thing of the owner's other than an idea SHALL be without a check-in date.

#### Scenario: Reli's own record
- GIVEN a session recording a preference
- WHEN the preference Thing is created
- THEN it has no default check-in date and no "#New" tag

#### Scenario: An idea
- GIVEN a session capturing an idea
- WHEN it creates a Thing tagged "#Idea" with no check-in date
- THEN the Thing has no check-in date and no "#New" tag
