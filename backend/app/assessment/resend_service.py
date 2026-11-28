"""HR can explicitly replace the invitation token without creating another exam attempt."""
from uuid import uuid4

from sqlalchemy import select

from app.assessment.invitation_schemas import NotificationView, ReasonCommand
from app.assessment.invitation_service import InvitationService, queue_invitation
from app.assessment.models.exams import ExamAttempt
from app.core.clock import Clock
from app.core.errors import DomainError
from app.core.idempotency import ResultRef
from app.jobs.models import Job
from app.notifications.delivery_service import invitation_stopped
from app.notifications.models import MailConfig, Notification
from app.recruitment.models import RecruitmentEvent
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent


class InvitationResendService(InvitationService):
    """Reuse invitation authorization, token issuance, and durable delivery."""

    def resend(self, actor, attempt_id: int, reason: str) -> NotificationView:
        """Rotate the token only for an active, unopened attempt, using the current mail revision."""
        reason = ReasonCommand(reason=reason).reason
        with self.evaluations.candidates.identity_write():
            with self.uow_factory() as uow:
                attempt = uow.session.get(ExamAttempt, attempt_id)
                if attempt is None:
                    raise DomainError('RESOURCE_NOT_FOUND', 404, '考次不存在')
                application_id = attempt.application_id
                scope = self.evaluations.resource_scope(uow, application_id)
            def command(uow, fresh):
                session = uow.session
                app = self._application(uow, application_id)
                attempt = session.get(ExamAttempt, attempt_id, with_for_update=True, populate_existing=True)
                configs = list(session.scalars(select(MailConfig).order_by(MailConfig.id).with_for_update()))
                active = [config for config in configs if config.state == 'active']
                job = session.get(Job, app.job_id, with_for_update=True, populate_existing=True)
                now = utc_naive(Clock().now())
                if (attempt.state != 'not_started' or attempt.invite_status in {'revoked', 'expired'}
                        or attempt.valid_until <= now or app.current_round != attempt.round_no
                        or job.status != 'open' or app.ended_at or app.stage in {'hired', 'rejected', 'withdrawn'}):
                    raise DomainError('INVITATION_RESEND_BLOCKED', 409, '仅能重发当前有效且未开考的邀请')
                if not self.readiness.mail_ready(active) or not self.tokens.cipher:
                    raise DomainError('INVITATION_MAIL_UNAVAILABLE', 409, '请先配置可用邮件连接')
                previous = session.scalar(select(Notification).where(
                    Notification.attempt_id == attempt.id, Notification.purpose == 'exam_invite',
                ).order_by(Notification.id.desc()).limit(1).with_for_update())
                if previous is None or previous.status == 'sending':
                    raise DomainError('INVITATION_RESEND_BLOCKED', 409, '请等待发送结果后再核对重发')
                event = session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == previous.event_key).with_for_update())
                if event is not None:
                    if event.state == 'processing' or (previous.status == 'pending' and (
                        event.state == 'cancelled' or invitation_stopped(session, job, event))):
                        raise DomainError('INVITATION_RESEND_BLOCKED', 409, '请等待发送核对或取消处理完成')
                    event.private_payload_ciphertext = None
                    if event.state == 'pending':
                        event.state = 'cancelled'
                if previous.status == 'pending':
                    previous.status = 'cancelled'
                attempt.invite_status = 'pending'
                token = self.tokens.rotate(uow, attempt.id)
                notice = queue_invitation(uow, attempt, active[0].id, f'exam-resend:{attempt.id}:{uuid4().hex}',
                                          'resend', now, token)
                details = {'attempt_id': attempt.id, 'notification_id': notice.id,
                           'previous_status': previous.status, 'reason': reason}
                session.add(RecruitmentEvent(application_id=app.id, event_type='invitation.resent',
                                             actor_id=fresh.user_id, content=details))
                self.audit(uow, fresh, 'invitation.resend', 'exam_attempt', attempt.id, details)
                return ResultRef('notification', notice.id, 202)

            ref = self.execute(actor, 'exam.invite', scope, 'invitation.resend',
                               {'attempt_id': attempt_id, 'reason': reason}, command)
            with self.uow_factory() as uow:
                self.authorize(uow, actor, 'exam.invite', self.evaluations.resource_scope(uow, application_id))
                notice = uow.session.get(Notification, ref.entity_id)
                return NotificationView(id=str(notice.id), attempt_id=str(notice.attempt_id), purpose=notice.purpose,
                                        status=notice.status, mail_config_id=str(notice.mail_config_id),
                                        attempt_count=notice.attempt_count, error_code=notice.last_error_code)
