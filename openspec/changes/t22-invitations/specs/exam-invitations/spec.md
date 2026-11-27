## ADDED Requirements

### Requirement: Qualification and unique exam round
The system SHALL revalidate current evidence and technical prerequisites before creating a unique exam round and durable notification.

#### Scenario: Concurrent automatic triggers
- **WHEN** two workers attempt to invite from the same qualified current evaluation
- **THEN** only one exam round and one pending notification are created

#### Scenario: Stale or manually scoped evaluation
- **WHEN** an evaluation is superseded or is marked manual only
- **THEN** it cannot start an automatic invitation

#### Scenario: HR revokes an unstarted invitation
- **WHEN** an authorized HR user revokes an unstarted attempt at its current revision
- **THEN** the token digest and pending encrypted delivery payload are cleared and the attempt is not automatically revived
