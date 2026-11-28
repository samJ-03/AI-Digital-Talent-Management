"""Candidate credentials are scoped to one attempt and never grant staff permissions."""
from datetime import datetime

from sqlalchemy import select

from app.assessment.models.exams import ExamAttempt
from app.core.access import ActorContext
from app.core.clock import Clock
from app.core.errors import DomainError
from app.recruitment.models import Application
from app.runtime.job_service import utc_naive


def unavailable():
    """Use one response for invalid, expired, rotated and revoked candidate credentials."""
    return DomainError('CANDIDATE_ACCESS_REQUIRED', 401, '请通过有效邀请链接重新核验')


def bound_attempt(session, attempt_id, digest, lock=False):
    """Revalidate the invitation and its canonical application at every access boundary."""
    attempt = session.get(ExamAttempt, attempt_id)
    if attempt is None:
        raise unavailable()
    app = session.get(Application, attempt.application_id, with_for_update=lock, populate_existing=lock)
    if lock:
        attempt = session.scalar(select(ExamAttempt).where(ExamAttempt.id == attempt_id)
                                 .with_for_update().execution_options(populate_existing=True))
    if (attempt is None or attempt.invitation_token_hash != digest
            or attempt.invite_status not in {'sent', 'delivery_unknown'}
            or app is None or app.relationship_state != 'active' or app.canonical_application_id
            or app.current_round != attempt.round_no or app.ended_at
            or app.stage in {'rejected', 'withdrawn', 'hired'}):
        raise unavailable()
    return attempt, app


def verification_deadline(attempt) -> datetime:
    """Resume an ongoing exam until its own deadline, even if the original invite expired."""
    deadline = (attempt.deadline_at if attempt.state == 'in_progress' else
                attempt.valid_until if attempt.state == 'not_started' else None)
    if deadline is None or deadline <= utc_naive(Clock().now()):
        raise unavailable()
    return deadline


class CandidateSessionStore:
    """Store opaque exam sessions in a namespace separate from staff credentials."""

    TTL = 8 * 60 * 60

    def __init__(self, redis, namespace, uow_factory):
        from app.assessment.code_store import CodeStore
        self.store = CodeStore(redis, namespace)
        self.uow_factory = uow_factory

    def create(self, attempt_id, invitation_digest, context, code):
        """Consume the challenge and create the independent exam session atomically."""
        return self.store.promote(attempt_id, invitation_digest, context, code, self.TTL)

    def require(self, session_id: str) -> ActorContext:
        """Resolve the single permitted attempt, rechecking revocation and rotation in MySQL."""
        attempt_id, digest = self.binding(session_id)
        with self.uow_factory() as uow:
            _, app = bound_attempt(uow.session, attempt_id, digest)
            return ActorContext('candidate', candidate_id=app.candidate_id, attempt_id=attempt_id)

    def binding(self, session_id: str) -> tuple[int, str]:
        """Resolve the opaque credential for services that recheck it in their SQL transaction."""
        return self.store.bindings('exam', session_id)
