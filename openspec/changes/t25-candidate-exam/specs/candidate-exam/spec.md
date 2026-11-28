## ADDED Requirements

### Requirement: Server timed candidate exam

The system SHALL expose only the session-bound attempt and enforce its cutoff on the server.

#### Scenario: A candidate starts and reconnects

- **WHEN** the candidate acknowledges the instructions, opens the exam and later reconnects
- **THEN** the system preserves the original deadline and returns the candidate's saved work without grading materials

#### Scenario: Two devices save against the same revision

- **WHEN** the candidate submits an answer using a stale revision
- **THEN** the system returns the current revision and that candidate's saved answer without overwriting it

#### Scenario: The opening has been closed

- **WHEN** a candidate first tries to start after the job closes
- **THEN** the system refuses first start and leaves already started exams available until their own cutoff

### Requirement: Once-only exam submission

The system SHALL freeze only saved answers and persist one grading event when an exam is submitted.

#### Scenario: The browser is closed at the cutoff

- **WHEN** the deadline passes without a manual submission
- **THEN** the scheduler submits the attempt and no late answer is accepted

#### Scenario: Manual and scheduled submission overlap

- **WHEN** a candidate request and the deadline scanner submit concurrently
- **THEN** they retain a single submission and a single grading event; the receipt discloses no score

#### Scenario: An unopened valid invitation expires

- **WHEN** an accessible invitation expires without starting
- **THEN** the scheduler marks it no-show without creating a submission or changing the HR decision
