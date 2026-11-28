"""Single transaction boundary for both manual and scheduled exam submissions."""
from datetime import timezone

from app.assessment.exam_schemas import SubmissionReceipt
from app.core.errors import DomainError
from app.runtime.models import OutboxEvent


def receipt_for(attempt):
    """Map internal grading states to the candidate's receipt without disclosing scores."""
    if attempt.submitted_at is None:
        raise DomainError('EXAM_NOT_SUBMITTED', 409, '考试尚未交卷')
    state = ('completed' if attempt.state == 'finalized' else
             'processing' if attempt.state in {'grading', 'pending_review'} else 'submitted')
    return SubmissionReceipt(state=state, submitted_at=attempt.submitted_at.replace(tzinfo=timezone.utc),
                             submission_reason=attempt.submission_reason)


def submit_once(uow, attempt, now, reason):
    """Freeze answers under the caller's attempt lock and create one durable grading event."""
    if attempt.submitted_at is not None:
        return receipt_for(attempt)
    if attempt.state != 'in_progress' or attempt.deadline_at is None:
        raise DomainError('EXAM_NOT_STARTED', 409, '考试尚未开始')
    attempt.state = 'submitted'
    attempt.submitted_at = now
    attempt.submission_reason = reason
    # T26 consumes this event after it can handle grading; the generic Celery dispatcher
    # only sends job.dispatch events and cannot prematurely fail a T25 submission.
    uow.session.add(OutboxEvent(event_type='exam.grade', aggregate_type='exam_attempt',
                                aggregate_id=attempt.id, event_key=f'exam.grade:{attempt.id}:1',
                                payload_refs={'attempt_id': attempt.id, 'submission_revision': 1},
                                next_attempt_at=now))
    return receipt_for(attempt)
