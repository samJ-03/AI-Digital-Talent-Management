"""Deliver each durable submission event through the existing job runner."""
from sqlalchemy import select

from app.assessment.models.exams import ExamAttempt
from app.core.clock import Clock
from app.core.errors import DomainError
from app.core.idempotency import ResultRef
from app.core.uow import make_uow
from app.runtime.job_service import BackgroundJobService, JobSpec, utc_naive
from app.runtime.models import OutboxEvent


def grade_refs(attempt_id):
    """Return the only permitted T25 submission reference."""
    return {'attempt_id': attempt_id, 'submission_revision': 1}


class GradeDispatch:
    """Turn a pending exam event into one durable grading job in the same transaction."""

    def __init__(self, uow_factory=make_uow):
        self.uow_factory = uow_factory

    def consume_due(self, limit=100):
        """Consume due events independently of model availability."""
        with self.uow_factory() as uow:
            events = list(uow.session.scalars(select(OutboxEvent).where(
                OutboxEvent.event_type == 'exam.grade', OutboxEvent.state == 'pending',
                OutboxEvent.next_attempt_at <= utc_naive(Clock().now()),
            ).order_by(OutboxEvent.id).limit(limit).with_for_update(skip_locked=True)))
            jobs, count = BackgroundJobService(self.uow_factory), 0
            for event in events:
                attempt = uow.session.get(ExamAttempt, event.aggregate_id)
                refs = grade_refs(event.aggregate_id)
                if (attempt is None or attempt.submitted_at is None or event.aggregate_type != 'exam_attempt'
                        or event.event_key != f'exam.grade:{attempt.id}:1' or event.payload_refs != refs):
                    event.state = 'cancelled'
                    continue
                jobs.enqueue(uow, JobSpec('exam.grade', 'exam_attempt', attempt.id,
                                          f'exam-grade:{attempt.id}:1', refs))
                event.state = 'sent'
                count += 1
            uow.commit()
            return count


class GradeHandler:
    """Prepare optional suggestions outside locks and finalize under the valid job lease."""

    def __init__(self, service):
        self.service = service

    def prepare(self, lease):
        """Verify job refs before optional I/O; recheck them before any write."""
        jobs = BackgroundJobService(self.service.uow_factory)
        with self.service.uow_factory() as uow:
            job = jobs._owned(uow, lease)
            attempt_id = job.entity_id
            self._require_refs(job, attempt_id)
            first_try = job.attempt_count == 1
        # A recovered lease must be able to reach manual review without repeating optional I/O.
        advice = self.service.prepare(attempt_id) if first_try else None

        def persist(uow, job):
            self._require_refs(job, attempt_id)
            attempt = self.service.finalize(uow, attempt_id, advice)
            return ResultRef('exam_attempt', attempt.id, 200)

        return persist

    @staticmethod
    def _require_refs(job, attempt_id):
        if (job.job_type != 'exam.grade' or job.entity_type != 'exam_attempt' or job.entity_id != attempt_id
                or job.input_refs != grade_refs(attempt_id)):
            raise DomainError('INVALID_OUTPUT', 422, '评分任务引用无效')
