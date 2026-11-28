"""Prepare recruitment mail from frozen database references."""
from datetime import timezone
import json

from redis import Redis
from sqlalchemy import and_, or_, select
from app.audit.models import AuditLog
from hashlib import sha256
from hmac import compare_digest

from app.assessment.models.exams import ExamAttempt
from app.assessment.models.papers import PaperVersion
from app.assessment.candidate_sessions import bound_attempt, verification_deadline
from app.assessment.code_store import CodeStore
from app.core.clock import Clock
from app.core.errors import DomainError
from app.evaluation.models import EvaluationRun
from app.jobs.models import Job, JobVersion
from app.jobs.readiness import AutomationReadiness
from app.jobs.schemas import MailTemplate
from app.notifications.models import MailConfig, Notification
from app.notifications.smtp_adapter import MailConnection, MailMessage, SmtpAdapter
from app.recruitment.models import Application
from app.runtime.job_service import utc_naive
from app.talents.models import Candidate


class NotificationDelivery:
    """Render a plain text message without exposing the invitation secret to the queue."""

    def __init__(self, settings, adapter=None):
        self.settings = settings
        self.readiness = AutomationReadiness(settings)
        self.adapter = adapter or SmtpAdapter(self.readiness.cipher)

    def prepare(self, session, notice, event, attempt, application, job, config):
        """Build the SMTP request under current locks; perform the I/O after commit."""
        if not config or config.state != 'active' or not self.readiness.mail_ready([config]):
            raise DomainError('MAIL_CONFIG_DISABLED', 409, '原邮件配置不可用')
        connection = MailConnection(config.id, config.smtp_host, config.smtp_port, config.tls_mode,
                                    config.sender_address, config.username, config.secret_ciphertext)
        if notice.purpose == 'verify_code':
            return connection, self._verification_message(session, notice, event, attempt)
        run = session.get(EvaluationRun, attempt.evaluation_run_id)
        version = session.get(JobVersion, run.job_version_id) if run else None
        paper = session.get(PaperVersion, attempt.paper_version_id)
        candidate = session.get(Candidate, application.candidate_id)
        cipher = self.readiness.cipher
        if not version or version.job_id != job.id or not paper or not candidate or not cipher:
            raise DomainError('INVALID_OUTPUT', 409, '邀考引用不可用')
        token = cipher.decrypt(event.private_payload_ciphertext)
        if not compare_digest(sha256(token.encode()).hexdigest(), attempt.invitation_token_hash or ''):
            raise DomainError('INVALID_OUTPUT', 409, '邀考入口不可用')
        url = f'{config.public_base_url.rstrip("/")}/candidate/exam#token={token}'
        expiry = attempt.valid_until.replace(tzinfo=timezone.utc).isoformat(timespec='minutes')
        fields = dict(candidate_name=candidate.display_name, job_title=job.title,
                      exam_url=url, valid_until=expiry)
        subject, body = '在线考试邀请', ''
        if version.mail_template:
            template = MailTemplate.model_validate(version.mail_template)
            # A token in a subject can appear in previews, dashboards, and SMTP diagnostics.
            subject = template.subject.format_map({**fields, 'exam_url': ''})
            body = template.body.format_map(fields) + '\n\n'
        body += f'招聘岗位：{job.title}\n考试时长：{paper.duration_minutes} 分钟\n邀请有效至：{expiry}\n'
        if url not in body:
            body += f'专属考试入口：{url}\n'
        return connection, MailMessage(notice.recipient_snapshot, subject.replace('\r', ' ').replace('\n', ' '),
                                       body, f'<exam-invite-{notice.id}@talent.local>')

    def _verification_message(self, session, notice, event, attempt):
        """Recheck and activate the committed challenge at the SMTP boundary."""
        expired = DomainError('VERIFICATION_EXPIRED', 409, '验证码已失效')
        if not event.expires_at or notice.recipient_snapshot != attempt.email_snapshot:
            raise expired
        payload = json.loads(self.readiness.cipher.decrypt(event.private_payload_ciphertext))
        if (not isinstance(payload, list) or len(payload) != 4
                or not all(isinstance(field, str) for field in payload)):
            raise DomainError('INVALID_OUTPUT', 409, '验证码邮件内容不可用')
        digest, code, context_key, proof = payload
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            raise DomainError('INVALID_OUTPUT', 409, '验证码邮件内容不可用')
        try:
            # The application and attempt have already been locked in send order.
            bound_attempt(session, attempt.id, digest)
            deadline = verification_deadline(attempt)
        except DomainError:
            raise expired from None
        ttl = int((min(deadline, event.expires_at) - utc_naive(Clock().now())).total_seconds())
        latest = session.scalar(select(Notification.id).where(
            Notification.attempt_id == attempt.id, Notification.purpose == 'verify_code',
        ).order_by(Notification.id.desc()).limit(1).with_for_update())
        if ttl < 1 or latest != notice.id:
            raise expired
        with Redis.from_url(self.settings.redis_url.get_secret_value(), socket_timeout=3, socket_connect_timeout=3) as redis:
            codes = CodeStore(redis, self.settings.session_namespace)
            if not codes.activate_challenge(attempt.id, digest, context_key, proof, ttl):
                raise expired
        return MailMessage(notice.recipient_snapshot, '在线考试邮箱验证码',
                           f'验证码：{code}\n请尽快在考试页面完成核验。请勿向他人透露此验证码。',
                           f'<verify-code-{notice.id}@talent.local>')

    def send(self, connection, message):
        """Send only the prevalidated request; SMTP outcomes are normalized by the adapter."""
        return self.adapter.send(connection, message)


def invitation_stopped(session, job, event):
    """A pause or opt-out is permanent for already queued invitations."""
    automatic = event.payload_refs.get('mode') == 'automatic'
    if job.status != 'open' or (automatic and not job.auto_invite_enabled):
        return True
    stopped = and_(AuditLog.action == 'job.state',
                   AuditLog.change_summary['state'].as_string().in_(['paused', 'closed']))
    if automatic:
        stopped = or_(stopped, and_(AuditLog.action == 'job.automation',
                                    AuditLog.change_summary['enabled'].as_boolean().is_(False)))
    # Job is locked by the caller. Use a current read, including commits after this UoW's snapshot.
    return session.scalar(select(AuditLog.id).where(
        AuditLog.entity_type == 'job', AuditLog.entity_id == job.id,
        AuditLog.created_at > event.created_at, AuditLog.result == 'success', stopped,
    ).limit(1).with_for_update(read=True)) is not None


def lock_delivery(session, notification_id):
    """Load the invitation data in the same lock order used for resend."""
    notice = session.get(Notification, notification_id)
    attempt = session.get(ExamAttempt, notice.attempt_id) if notice else None
    if attempt is None or notice.purpose not in {'exam_invite', 'verify_code'}:
        return None
    application = session.get(Application, attempt.application_id, with_for_update=True, populate_existing=True)
    attempt = session.get(ExamAttempt, attempt.id, with_for_update=True, populate_existing=True)
    config = session.get(MailConfig, notice.mail_config_id, with_for_update=True, populate_existing=True)
    job = session.get(Job, application.job_id, with_for_update=True, populate_existing=True)
    notice = session.get(Notification, notification_id, with_for_update=True, populate_existing=True)
    return notice, attempt, application, job, config
