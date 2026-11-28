## ADDED Requirements

### Requirement: Durable frozen exam scoring

The system SHALL turn one submitted attempt into one durable grade job and calculate objective points from the frozen paper.

#### Scenario: No subjective answer to review

- **WHEN** a submitted paper has only objective items or blank short answers
- **THEN** the worker publishes an initial official report with blank answers worth zero

#### Scenario: Optional model unavailable

- **WHEN** an answered short question has no valid and current model suggestion
- **THEN** it still enters HR review with no AI or formal score

### Requirement: Scoped HR score revisions

The system SHALL allow scoped HR to update answered short questions and publish immutable report versions using current revisions.

#### Scenario: Review and finalization race

- **WHEN** a change to an answer review competes with finalization
- **THEN** both commands share one attempt lock and finalization uses only the confirmed current scores

#### Scenario: HR opens a formal version for revision

- **WHEN** authorized HR reopens a confirmed report with the current attempt version and a reason
- **THEN** the previous report remains readable and a replacement requires a fresh review
