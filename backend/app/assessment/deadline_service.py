"""Collect due attempts independently of browser activity."""
from sqlalchemy import select

from app.assessment.models.exams import ExamAttempt
from app.assessment.submission import submit_once
from app.core.uow import make_uow
from app.runtime.job_service import utc_naive


class DeadlineService:
    """Use the indexed cutoff and the same submit transition as candidate requests."""

    def __init__(self, uow_factory=make_uow):
        self.uow_factory = uow_factory

    def submit_due(self, now, limit):
        """Lock and collect a bounded batch, skipping attempts being updated by candidates."""
        if not 1 <= limit <= 1000:
            raise ValueError('Deadline limit must be 1..1000')
        now = utc_naive(now)
        with self.uow_factory() as uow:
            count = 0
            for attempt in self._lock_due(uow, ExamAttempt.deadline_at, now, limit,
                                          ExamAttempt.state == 'in_progress'):
                if (attempt.state == 'in_progress'
                        and attempt.deadline_at is not None and attempt.deadline_at <= now):
                    submit_once(uow, attempt, now, 'timeout')
                    count += 1
            uow.commit()
        return count

    def expire_unopened(self, now, limit):
        """Mark expired accessible invitations as no-show without grading or rejecting."""
        if not 1 <= limit <= 1000:
            raise ValueError('Expiry limit must be 1..1000')
        now = utc_naive(now)
        statuses = {'sent', 'delivery_unknown'}
        with self.uow_factory() as uow:
            count = 0
            for attempt in self._lock_due(uow, ExamAttempt.valid_until, now, limit,
                                          ExamAttempt.state == 'not_started',
                                          ExamAttempt.invite_status.in_(statuses)):
                if (attempt.state == 'not_started' and attempt.invite_status in statuses
                        and attempt.valid_until <= now):
                    attempt.state = 'no_show'
                    attempt.invite_status = 'expired'
                    attempt.invitation_token_hash = None
                    count += 1
            uow.commit()
        return count

    @staticmethod
    def _lock_due(uow, cutoff, now, limit, *conditions):
        """Select likely rows, then lock the current version by primary key."""
        ids = list(uow.session.scalars(select(ExamAttempt.id).where(cutoff <= now, *conditions)
                                      .order_by(cutoff, ExamAttempt.id).limit(limit)))
        for attempt_id in ids:
            attempt = uow.session.scalar(select(ExamAttempt).where(
                ExamAttempt.id == attempt_id).with_for_update(skip_locked=True))
            if attempt is not None:
                yield attempt
