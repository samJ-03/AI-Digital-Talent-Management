"""Exchange an invitation for email verification without exposing exam content."""
from datetime import timedelta
from hashlib import sha256
import json
from secrets import randbelow
from uuid import uuid4

from sqlalchemy import select

from app.assessment.candidate_sessions import CandidateSessionStore, bound_attempt, unavailable, verification_deadline
from app.assessment.code_store import CodeStore, rate_limited
from app.assessment.models.exams import ExamAttempt
from app.core.clock import Clock
from app.core.errors import DomainError
from app.jobs.readiness import AutomationReadiness
from app.notifications.models import MailConfig, Notification
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent


class CandidateAccessService:
    """Bind every temporary credential to an attempt and the current invitation revision."""

    def __init__(self, runtime):
        self.uow_factory = runtime.uow_factory
        self.codes = CodeStore(runtime.redis, runtime.settings.session_namespace)
        self.sessions = CandidateSessionStore(runtime.redis, runtime.settings.session_namespace, self.uow_factory)
        self.readiness = AutomationReadiness(runtime.settings)

    def exchange(self, invitation_token, existing_context=''):
        """Validate the token and return only a masked address and short-lived context."""
        digest = sha256(invitation_token.encode()).hexdigest()
        with self.uow_factory() as uow:
            attempt_id = uow.session.scalar(select(ExamAttempt.id).where(ExamAttempt.invitation_token_hash == digest))
            if attempt_id is None:
                raise unavailable()
            attempt, _ = bound_attempt(uow.session, attempt_id, digest)
            now = Clock().now()
            remaining = int((verification_deadline(attempt) - utc_naive(now)).total_seconds())
            if remaining < 1:
                raise unavailable()
            ttl = min(self.codes.CONTEXT_TTL, remaining)
            existing_ttl = self.codes.existing_context_ttl(existing_context, attempt_id, digest)
            if existing_ttl:
                credential, ttl = existing_context, min(ttl, existing_ttl)
            else:
                self.codes.limit_exchange(attempt_id)
                credential = self.codes.context(attempt_id, digest, ttl)
            name, _, domain = attempt.email_snapshot.partition('@')
            return credential, ttl, {
                'id': sha256(credential.encode()).hexdigest(),
                'masked_email': name[:1] + '***@' + domain,
                'expires_at': now + timedelta(seconds=ttl),
            }

    def send_code(self, context_id):
        """Queue a code only for the attempt's frozen recipient and currently usable mail revision."""
        attempt_id, digest = self.codes.bindings('verify', context_id)
        with self.uow_factory() as uow:
            attempt, _ = bound_attempt(uow.session, attempt_id, digest, lock=True)
            now = utc_naive(Clock().now())
            ttl = min(self.codes.CODE_TTL, int((verification_deadline(attempt) - now).total_seconds()))
            if ttl < 1:
                raise unavailable()
            # The attempt lock serializes send requests; rolled-back messages never count.
            recent = uow.session.scalar(select(Notification.id).where(
                Notification.attempt_id == attempt.id, Notification.purpose == 'verify_code',
                Notification.created_at > now - timedelta(seconds=self.codes.RESEND_INTERVAL),
            ).limit(1).with_for_update())
            if recent is not None:
                raise rate_limited(self.codes.RESEND_INTERVAL)
            configs = list(uow.session.scalars(select(MailConfig).where(MailConfig.state == 'active').with_for_update()))
            cipher = self.readiness.cipher
            if not cipher or not self.readiness.mail_ready(configs):
                raise DomainError('VERIFICATION_MAIL_UNAVAILABLE', 503, '验证邮件暂不可用')
            code = f'{randbelow(1000000):06d}'
            key = f'verify-code:{attempt.id}:{uuid4().hex}'
            notice = Notification(attempt_id=attempt.id, event_key=key, purpose='verify_code',
                                  recipient_snapshot=attempt.email_snapshot, mail_config_id=configs[0].id)
            uow.session.add(notice)
            uow.session.flush()
            context_key, proof = self.codes.prepare_challenge(context_id, code)
            uow.session.add(OutboxEvent(event_type='notification.send', aggregate_type='notification',
                                        aggregate_id=notice.id, event_key=key,
                                        payload_refs={'notification_id': notice.id, 'attempt_id': attempt.id,
                                                      'mode': 'verify_code'},
                                        private_payload_ciphertext=cipher.encrypt(json.dumps([digest, code, context_key, proof])),
                                        expires_at=now + timedelta(seconds=ttl), next_attempt_at=now))
            uow.commit()

    def verify(self, context_id, code):
        """Atomically trade the valid code for one exam session; never return a credential in JSON."""
        attempt_id, digest = self.codes.bindings('verify', context_id)
        with self.uow_factory() as uow:
            attempt, _ = bound_attempt(uow.session, attempt_id, digest, lock=True)
            verification_deadline(attempt)
            credential = self.sessions.create(attempt_id, digest, context_id, code)
            return credential, {'attempt_id': str(attempt_id), 'state': attempt.state}
