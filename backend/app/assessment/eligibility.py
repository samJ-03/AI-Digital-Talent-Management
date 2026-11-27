"""Pure invitation qualification rules; no side effects."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class InvitationSnapshot:
    """Current facts resolved by the invitation transaction."""

    job_open: bool
    email_valid: bool
    duplicate_clear: bool
    paper_ready: bool
    mail_ready: bool
    current: bool
    automation: bool
    invitation_mode: str
    screening: str | None
    score: Decimal | None
    threshold: Decimal


@dataclass(frozen=True, slots=True)
class EligibilityResult:
    """Stable blocking reasons suitable for the HR interface."""

    allowed: bool
    reasons: tuple[str, ...]


class InvitationEligibility:
    """Keep technical gates mandatory even for an HR exception."""

    def check(self, snapshot: InvitationSnapshot, mode: str) -> EligibilityResult:
        """Evaluate the snapshot for automatic, manual or explicit override mode."""
        if mode not in {'automatic', 'manual', 'override'}:
            raise ValueError('Unknown invitation mode')
        reasons = [
            reason for valid, reason in (
                (snapshot.job_open, 'JOB_NOT_OPEN'),
                (snapshot.email_valid, 'EMAIL_REQUIRED'),
                (snapshot.duplicate_clear, 'CANDIDATE_NOT_READY'),
                (snapshot.paper_ready, 'PAPER_NOT_PUBLISHED'),
                (snapshot.mail_ready, 'MAIL_NOT_VERIFIED'),
                (snapshot.current, 'EVALUATION_SOURCE_STALE'),
            ) if not valid
        ]
        if mode == 'automatic' and (not snapshot.automation or snapshot.invitation_mode != 'auto_allowed'):
            reasons.append('AUTOMATION_DISABLED')
        if mode != 'override':
            if snapshot.screening != 'pass':
                reasons.append('SCREENING_NOT_PASSED')
            if snapshot.score is None or snapshot.score < snapshot.threshold:
                reasons.append('MATCH_THRESHOLD_NOT_MET')
        return EligibilityResult(not reasons, tuple(reasons))
