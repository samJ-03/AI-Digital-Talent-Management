## ADDED Requirements

### Requirement: Human recruitment decisions are scoped and versioned

The system SHALL require authorized HR, a reason, an idempotency key and the current relationship version to change its stage or reopen a terminal relationship.

#### Scenario: Concurrent decisions

- **WHEN** two different decisions are submitted for the same application version
- **THEN** only one changes the stage and appends a history event

#### Scenario: Explicit reopening

- **WHEN** HR reopens a terminal application with no outstanding exam
- **THEN** it returns to manual review with an appended reason and no automatic invitation

#### Scenario: Preserve outstanding examinations

- **WHEN** HR attempts to advance beyond assessment while there is an outstanding examination
- **THEN** progression is rejected and the examination remains intact

### Requirement: Interview notes stay in the job scope

The system SHALL append interview evaluations to the job relationship history and exclude them from shared profile facts and embeddings.

#### Scenario: Cross-department profile access

- **WHEN** HR reads shared candidate facts without the job's recruitment permission
- **THEN** the response does not contain the interview note
