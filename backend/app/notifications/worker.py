"""Bridge invitation outbox events to jobs and finalize SMTP under a valid lease."""
from sqlalchemy import select

from app.core.clock import Clock
from app.core.errors import DomainError
from app.core.idempotency import ResultRef
from app.core.uow import make_uow
from app.notifications.delivery_service import NotificationDelivery, invitation_stopped, lock_delivery
from app.notifications.models import Notification
from app.notifications.smtp_adapter import DeliveryResult
from app.runtime.job_service import BackgroundJobService, JobSpec, TerminalJobFailure, utc_naive
from app.runtime.models import OutboxEvent


def locked_event(uow, notice):
    """Lock the domain event for exactly this notice."""
    return uow.session.scalar(select(OutboxEvent).where(
        OutboxEvent.event_key == notice.event_key, OutboxEvent.event_type == 'notification.send',
        OutboxEvent.aggregate_type == 'notification', OutboxEvent.aggregate_id == notice.id,
    ).with_for_update())


def close_exhausted_notification(uow, job):
    """Recover a terminal job without performing SMTP; the caller holds the job lock."""
    locked = lock_delivery(uow.session, job.entity_id)
    if locked is None:
        return
    notice, attempt, *_ = locked
    event = locked_event(uow, notice)
    if event is None or notice.status not in {'pending', 'sending'}:
        return
    if notice.status == 'sending':
        notice.status = event.state = 'unknown'
        notice.last_error_code = job.error_code = 'SMTP_DELIVERY_UNKNOWN'
        outcome = 'delivery_unknown'
    else:
        notice.status = event.state = 'failed'
        notice.last_error_code = 'ATTEMPT_LIMIT'
        outcome = 'delivery_failed'
    event.private_payload_ciphertext = None
    event.lease_until = None
    if notice.purpose == 'exam_invite' and attempt.state == 'not_started' and attempt.invite_status == 'pending':
        attempt.invite_status = outcome


class NotificationDispatch:
    """Convert pending recruitment email into persistent ID-only jobs."""

    def __init__(self, uow_factory=make_uow):
        self.uow_factory = uow_factory

    def consume_due(self, limit=100):
        """Consume due events atomically with job enqueue, preserving the private payload."""
        jobs = BackgroundJobService(self.uow_factory)
        with self.uow_factory() as uow:
            events = list(uow.session.scalars(select(OutboxEvent).where(
                OutboxEvent.event_type == 'notification.send',
                OutboxEvent.aggregate_type == 'notification',
                OutboxEvent.state == 'pending', OutboxEvent.next_attempt_at <= utc_naive(Clock().now()),
                OutboxEvent.payload_refs['mode'].as_string().in_(['automatic', 'manual', 'override', 'resend', 'verify_code']),
            ).order_by(OutboxEvent.id).limit(limit).with_for_update(skip_locked=True)))
            for event in events:
                notice_id = event.aggregate_id
                jobs.enqueue(uow, JobSpec('notification.send', 'notification', notice_id,
                                          f'notify:{notice_id}', {'notification_id': notice_id}))
                event.next_attempt_at = None
            uow.commit()
            return len(events)


class NotificationSendHandler:
    """Persist an SMTP boundary before I/O so an orphaned send becomes unknown."""

    def __init__(self, uow_factory, settings, adapter=None):
        self.uow_factory = uow_factory
        self.delivery = NotificationDelivery(settings, adapter)

    def prepare(self, lease):
        """Check the current invitation and SMTP configuration before crossing the I/O boundary."""
        request = None
        with self.uow_factory() as uow:
            jobs = BackgroundJobService(self.uow_factory)
            job = jobs._owned(uow, lease)
            notice_id = job.entity_id
            if job.entity_type != 'notification' or job.input_refs != {'notification_id': notice_id}:
                return lambda *_: TerminalJobFailure('INVALID_OUTPUT')
            rows = lock_delivery(uow.session, notice_id)
            if rows is None:
                return lambda *_: TerminalJobFailure('INVALID_OUTPUT')
            notice, attempt, application, opening, config = rows
            event = locked_event(uow, notice)
            if event is None or event.payload_refs.get('attempt_id') != attempt.id or event.payload_refs.get('notification_id') != notice.id:
                return lambda *_: TerminalJobFailure('INVALID_OUTPUT')
            verification = notice.purpose == 'verify_code'
            allowed_modes = {'verify_code'} if verification else {'automatic', 'manual', 'override', 'resend'}
            if event.payload_refs.get('mode') not in allowed_modes:
                return lambda *_: TerminalJobFailure('INVALID_OUTPUT')
            now = utc_naive(Clock().now())
            if notice.status == 'sending' or event.state == 'processing':
                result = DeliveryResult('unknown', error_code='SMTP_DELIVERY_UNKNOWN')
            elif event.state == 'cancelled' or notice.status == 'cancelled' or attempt.invite_status == 'revoked':
                result = DeliveryResult('cancelled')
            elif notice.status == 'accepted':
                result = DeliveryResult('accepted', notice.provider_message_id)
            elif notice.status == 'unknown':
                result = DeliveryResult('unknown', error_code='SMTP_DELIVERY_UNKNOWN')
            elif not verification and (invitation_stopped(uow.session, opening, event) or application.ended_at
                  or application.relationship_state != 'active' or application.canonical_application_id
                  or application.current_round != attempt.round_no or application.stage in {'hired', 'rejected', 'withdrawn'}):
                result = DeliveryResult('cancelled', error_code='INVITATION_REVOKED')
            elif not verification and attempt.state != 'not_started':
                result = DeliveryResult('cancelled')
            elif not verification and (attempt.valid_until <= now or event.expires_at is None or event.expires_at <= now):
                result = DeliveryResult('cancelled', error_code='INVITATION_EXPIRED')
            elif notice.status == 'failed':
                result = DeliveryResult('failed', error_code=notice.last_error_code)
            elif not event.private_payload_ciphertext:
                result = DeliveryResult('failed', error_code='INVALID_OUTPUT')
            else:
                try:
                    request = self.delivery.prepare(uow.session, notice, event, attempt, application, opening, config)
                except DomainError as exc:
                    state = 'cancelled' if exc.code == 'VERIFICATION_EXPIRED' else 'failed'
                    result = DeliveryResult(state, error_code=exc.code)
                except ValueError:
                    result = DeliveryResult('failed', error_code='INVALID_OUTPUT')
                else:
                    # Locks and rendering may have consumed the remaining lease.
                    jobs._owned(uow, lease)
                    notice.status = 'sending'
                    notice.attempt_count += 1
                    event.state = 'processing'
                    event.lease_until = utc_naive(lease.lease_until)
                    event.private_payload_ciphertext = None
                    uow.commit()
        if request is not None:
            if Clock().now() >= lease.lease_until:
                raise DomainError('STALE_JOB_LEASE', 409, '任务租约已失效')
            try:
                result = self.delivery.send(*request)
            except Exception:
                # The adapter crossed the send boundary; its exception text could contain sensitive data.
                result = DeliveryResult('unknown', error_code='SMTP_DELIVERY_UNKNOWN')

        def finalize(uow, job):
            """Store the delivery result atomically with the job's lease completion."""
            locked = lock_delivery(uow.session, notice_id)
            if locked is None:
                return TerminalJobFailure('INVALID_OUTPUT')
            notice, attempt, *_ = locked
            event = locked_event(uow, notice)
            if event is None:
                return TerminalJobFailure('INVALID_OUTPUT')
            latest = notice.purpose == 'exam_invite' and uow.session.scalar(select(Notification.id).where(
                Notification.attempt_id == attempt.id, Notification.purpose == 'exam_invite',
            ).order_by(Notification.id.desc()).limit(1).with_for_update()) == notice.id
            # A resend or revoke may have won while a preflight failure was being finalized.
            if notice.status != 'cancelled' and not (event.state == 'cancelled' and notice.status == 'failed'):
                notice.status = result.status
                notice.last_error_code = result.error_code
                if result.status == 'accepted' and notice.sent_at is None:
                    notice.provider_message_id = result.provider_message_id
                    notice.sent_at = utc_naive(Clock().now())
                event.state = 'sent' if result.status == 'accepted' else result.status
            event.private_payload_ciphertext = None
            event.lease_until = None
            if latest and attempt.state == 'not_started' and attempt.invite_status not in {'revoked', 'expired'}:
                if result.error_code in {'INVITATION_REVOKED', 'INVITATION_EXPIRED'}:
                    attempt.invite_status = 'expired' if result.error_code == 'INVITATION_EXPIRED' else 'revoked'
                    attempt.invitation_token_hash = None
                elif result.status in {'accepted', 'failed', 'unknown'}:
                    attempt.invite_status = {'accepted': 'sent', 'failed': 'delivery_failed',
                                             'unknown': 'delivery_unknown'}[result.status]
            if result.status in {'failed', 'unknown'}:
                return TerminalJobFailure(result.error_code or 'HANDLER_FAILED')
            return ResultRef('notification', notice.id, 200)

        return finalize
