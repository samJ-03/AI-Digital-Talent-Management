## ADDED Requirements

### Requirement: Candidate email verification

The system SHALL verify control of the attempt's frozen email address before issuing a candidate session.

#### Scenario: Exchange a valid invitation

- **WHEN** a candidate submits a current invitation token
- **THEN** the response contains masked metadata and a short-lived verification cookie without any exam questions

#### Scenario: Repeated verification attempts

- **WHEN** the candidate requests another code within the attempt's resend window or exceeds the attempt's wrong-code limit
- **THEN** the system returns a rate-limit response and does not create another candidate session

#### Scenario: Verify the active code

- **WHEN** a candidate submits the correct unexpired code from its own verification context
- **THEN** the system consumes it once and issues a separate session bound to the same attempt

#### Scenario: Invitation no longer valid

- **WHEN** the invitation changes or is revoked
- **THEN** credentials tied to the old invitation are rejected and waiting verification messages are not sent

#### Scenario: Resume a started exam

- **WHEN** the invitation's open-by time has passed but the active exam has not reached its deadline
- **THEN** the candidate can verify again for that attempt
