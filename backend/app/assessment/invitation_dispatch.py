"""Consume committed match and enablement events; SMTP delivery is separate."""
from datetime import timedelta

from sqlalchemy import select

from app.assessment.invitation_service import InvitationService
from app.core.clock import Clock
from app.core.errors import DomainError
from app.core.uow import make_uow
from app.evaluation.models import EvaluationRun
from app.jobs.models import Job
from app.recruitment.models import Application
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent


class InvitationDispatch:
    """Resume batched scans from durable cursors and safely retry mail configuration gaps."""

    def __init__(self, settings, uow_factory=make_uow):
        self.uow_factory = uow_factory
        self.service = InvitationService(uow_factory, settings=settings)

    def _scan(self, uow, event, limit):
        refs = event.payload_refs
        job = uow.session.get(Job, event.aggregate_id)
        if (event.aggregate_type != 'job' or refs.get('job_id') != event.aggregate_id
                or job is None or job.status != 'open' or not job.auto_invite_enabled
                or job.current_version_id != refs.get('job_version_id')):
            event.state = 'cancelled'
            return
        rows = list(uow.session.execute(select(Application.id, EvaluationRun.id).join(
            EvaluationRun, EvaluationRun.id == Application.current_evaluation_id
        ).where(Application.job_id == job.id, Application.id > refs.get('after_application_id', 0),
                Application.relationship_state == 'active', Application.canonical_application_id.is_(None),
                EvaluationRun.invitation_mode == 'auto_allowed',
                EvaluationRun.state == 'matched').order_by(Application.id).limit(limit + 1)))
        for app_id, run_id in rows[:limit]:
            self.service.automatic_in(uow, run_id)
        if len(rows) > limit:
            event.payload_refs = {**refs, 'after_application_id': rows[limit - 1][0]}
        else:
            event.state = 'sent'

    def consume_due(self, limit: int = 20):
        """Process only ready notifications; no external I/O in the transaction."""
        if not 1 <= limit <= 100:
            raise ValueError('Invitation batch limit must be 1..100')
        now = utc_naive(Clock().now())
        with self.uow_factory() as uow:
            ids = list(uow.session.scalars(select(OutboxEvent.id).where(
                OutboxEvent.event_type.in_(('invite.scan', 'invitation.evaluate.requested')),
                OutboxEvent.state == 'pending', OutboxEvent.next_attempt_at <= now,
            ).order_by(OutboxEvent.id).limit(limit)))
        for event_id in ids:
            with self.service.evaluations.candidates.identity_write(), self.uow_factory() as uow:
                event = uow.session.get(OutboxEvent, event_id, with_for_update=True, populate_existing=True)
                if event is None or event.state != 'pending' or event.next_attempt_at > now:
                    continue
                try:
                    with uow.session.begin_nested():
                        if not isinstance(event.payload_refs, dict):
                            event.state = 'cancelled'
                        elif event.event_type == 'invite.scan':
                            self._scan(uow, event, limit)
                        elif (event.aggregate_type != 'evaluation'
                              or event.payload_refs != {'evaluation_id': event.aggregate_id}):
                            event.state = 'cancelled'
                        else:
                            self.service.automatic_in(uow, event.aggregate_id)
                            event.state = 'sent'
                except DomainError as error:
                    if error.code != 'INVITATION_MAIL_UNAVAILABLE':
                        raise
                    event.next_attempt_at = now + timedelta(seconds=60)
                uow.commit()
        return len(ids)
