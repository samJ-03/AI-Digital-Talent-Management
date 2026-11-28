## ADDED Requirements

### Requirement: Safe delivery of exam invitations

The system SHALL distinguish SMTP acceptance from failure and uncertainty without exposing the invitation token in API responses, logs, or the task queue.

#### Scenario: The position is suspended before SMTP starts

- **WHEN** an outstanding invitation is processed after the position was paused or closed
- **THEN** its notification is cancelled and the old token is revoked even if the position reopened

#### Scenario: SMTP result is uncertain

- **WHEN** the SMTP receipt is lost or a worker loses its lease after marking the send
- **THEN** delivery is unknown and no automatic duplicate send takes place

### Requirement: Explicit resend of an unopened invitation

The system SHALL allow an authorized HR user to replace an unexpired, unstarted invitation token in its existing round after recording a reason.

#### Scenario: Client retries a request

- **WHEN** the same resend request is repeated with the same idempotency key
- **THEN** it returns the same notification without rotating the token again

#### Scenario: HR confirms a new resend

- **WHEN** HR sends a new valid resend command following manual review
- **THEN** the system freezes the current usable mail revision and invalidates the previous link without creating a new attempt
