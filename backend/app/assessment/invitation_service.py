"""Transactional invitation issuance and revocation for a canonical application."""
from datetime import timedelta, timezone

from sqlalchemy import or_, select

from app.assessment.eligibility import InvitationEligibility, InvitationSnapshot
from app.assessment.invitation_schemas import AttemptView, InvitationRequest, NewRoundRequest
from app.assessment.invitation_tokens import InvitationTokenService
from app.assessment.models.exams import ExamAttempt
from app.assessment.models.papers import Paper, PaperItem, PaperVersion
from app.core.access import ActorContext
from app.core.clock import Clock
from app.core.errors import DomainError
from app.core.hr_service import HrServiceBase
from app.core.idempotency import ResultRef
from app.core.uow import make_uow
from app.evaluation.models import EvaluationRun, MatchResult
from app.evaluation.service import EvaluationService
from app.jobs.models import Job, JobVersion
from app.jobs.readiness import AutomationReadiness
from app.notifications.models import MailConfig, Notification
from app.recruitment.models import Application, RecruitmentEvent
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent
from app.talents.identity_resolver import CanonicalResolver
from app.talents.models import Candidate


def queue_invitation(uow, attempt, config_id, key, mode, now, token):
    """Create the notification and its private outbox handoff in the caller's transaction."""
    session = uow.session
    notice = Notification(attempt_id=attempt.id, event_key=key, purpose='exam_invite',
                          recipient_snapshot=attempt.email_snapshot, mail_config_id=config_id)
    session.add(notice)
    session.flush()
    session.add(OutboxEvent(event_type='notification.send', aggregate_type='notification',
                            aggregate_id=notice.id, event_key=key,
                            payload_refs={'notification_id': notice.id, 'attempt_id': attempt.id, 'mode': mode},
                            private_payload_ciphertext=token.ciphertext, expires_at=token.expires_at,
                            next_attempt_at=now, state='pending'))
    return notice


class InvitationService(HrServiceBase):
    """Own the exam attempt, invite audit, and durable handoff to delivery."""

    def __init__(self, uow_factory=make_uow, idempotency_key=None, settings=None):
        super().__init__(uow_factory, idempotency_key)
        self.evaluations = EvaluationService(uow_factory)
        self.readiness = AutomationReadiness(settings)
        self.tokens = InvitationTokenService(self.readiness.cipher)

    def _application(self, uow, application_id):
        row = uow.session.get(Application, application_id, with_for_update=True, populate_existing=True)
        if row is None:
            raise DomainError('RESOURCE_NOT_FOUND', 404, '应聘关系不存在')
        if row.canonical_application_id or row.relationship_state != 'active':
            raise DomainError('APPLICATION_NOT_ACTIVE', 409, '请在主应聘关系操作')
        return row

    def _history(self, uow, row, identity):
        # History on merged applications still blocks an automatic first invite.
        history = select(Application.id).where(Application.job_id == row.job_id, or_(
            Application.candidate_id.in_((identity.root_id, *identity.alias_ids)),
            Application.canonical_application_id == row.id,
        ))
        return list(uow.session.scalars(select(ExamAttempt).where(
            ExamAttempt.application_id.in_(history)
        ).order_by(ExamAttempt.id).with_for_update()))

    def _paper_ready(self, uow, paper_version_id, department_id):
        version = uow.session.get(PaperVersion, paper_version_id) if paper_version_id else None
        if version is None:
            return False
        paper = uow.session.get(Paper, version.paper_id, with_for_update=True, populate_existing=True)
        version = uow.session.get(PaperVersion, version.id, with_for_update=True, populate_existing=True)
        return (paper is not None and paper.status == 'active' and paper.department_id == department_id
                and version.status == 'published' and version.duration_minutes > 0 and version.total_score > 0
                and (sum(uow.session.scalars(select(PaperItem.max_score).where(
                    PaperItem.paper_version_id == version.id))) == version.total_score))

    def _issue(self, uow, application_id, run_id, mode, actor=None, reason=None, paper_id=None):
        session = uow.session
        app = self._application(uow, application_id)
        if actor is not None:
            self.authorize(uow, actor, 'exam.invite', self.evaluations.resource_scope(uow, app.id))
        terminal = app.ended_at is not None or app.stage in {'hired', 'rejected', 'withdrawn'}
        run = session.get(EvaluationRun, run_id, with_for_update=True, populate_existing=True)
        if terminal or run is None or run.application_id != app.id or app.current_evaluation_id != run.id:
            raise DomainError('EVALUATION_SOURCE_STALE', 409, '本岗位当前评估不可用于邀考')
        identity = CanonicalResolver().resolve(uow, app.candidate_id, True)
        candidate = session.get(Candidate, identity.root_id, with_for_update=True, populate_existing=True)
        history = self._history(uow, app, identity)
        now = utc_naive(Clock().now())
        latest = next((a for a in reversed(history) if a.application_id == app.id and a.round_no == app.current_round), None)
        if mode != 'automatic' and paper_id is None and latest is not None and latest.evaluation_run_id == run_id:
            return latest
        if paper_id is None and history:
            raise DomainError('EXAM_ROUND_EXISTS', 409, '已存在考试历史，请显式创建新轮次')
        if paper_id is not None and (not history or any(
            a.state == 'in_progress' or (
                a.state == 'not_started' and a.invite_status not in {'revoked', 'expired'} and a.valid_until > now
            ) for a in history
        )):
            raise DomainError('EXAM_ROUND_BLOCKED', 409, '须已有历史考次且没有活动考次')
        mail_rows = list(session.scalars(select(MailConfig).order_by(MailConfig.id)
                                        .with_for_update().execution_options(populate_existing=True)))
        job = session.get(Job, app.job_id, with_for_update=True, populate_existing=True)
        version = session.get(JobVersion, run.job_version_id)
        match = session.scalar(select(MatchResult).where(MatchResult.evaluation_run_id == run.id))
        settled = run.state in {'matched', 'needs_review', 'screened_out'}
        ready = self.evaluations.is_current(uow, run) and settled
        selected_paper = paper_id if paper_id is not None else version.paper_version_id
        # Pass the current locked rows to the shared SMTP policy.
        active = [m for m in mail_rows if m.state == 'active']
        mail_ready = self.readiness.mail_ready(active) and self.tokens.cipher is not None
        snapshot = InvitationSnapshot(
            job.status == 'open', bool(candidate.email_valid and candidate.email_normalized),
            candidate.status == 'ready', self._paper_ready(uow, selected_paper, job.department_id),
            mail_ready, ready, job.auto_invite_enabled, run.invitation_mode, run.screening_result,
            match.total_score if match and match.state == 'valid' else None, version.invite_threshold,
        )
        allowed = InvitationEligibility().check(snapshot, mode)
        if not allowed.allowed:
            if allowed.reasons == ('MAIL_NOT_VERIFIED',):
                raise DomainError('INVITATION_MAIL_UNAVAILABLE', 409, '请先配置可用邮件连接')
            raise DomainError('INVITATION_BLOCKED', 409, '邀考前提未满足', {'reasons': list(allowed.reasons)})
        round_no = max([app.current_round, *(a.round_no for a in history)]) + 1 if paper_id is not None else app.current_round
        row = ExamAttempt(application_id=app.id, evaluation_run_id=run.id, paper_version_id=selected_paper,
                          round_no=round_no, email_snapshot=candidate.email_normalized,
                          valid_until=now + timedelta(hours=version.invite_valid_hours))
        session.add(row)
        session.flush()
        token = self.tokens.issue(uow, row.id)
        key = f'exam-invite:{row.id}'
        queue_invitation(uow, row, active[0].id, key, mode, now, token)
        app.current_round = round_no
        if app.stage == 'evaluating':
            app.stage = 'assessment'
        details = {'attempt_id': row.id, 'evaluation_id': run.id, 'mode': mode}
        if reason:
            details['reason'] = reason
        # Manual recruitment events require a real HR actor; automatic actions use the system audit.
        if actor is not None:
            session.add(RecruitmentEvent(application_id=app.id, event_type='invitation.issued',
                                         actor_id=actor.user_id, content=details))
        self.audit(uow, actor or ActorContext('system'), 'invitation.issue', 'exam_attempt', row.id, details)
        return row

    def _view(self, uow, row):
        notice = uow.session.scalar(select(Notification).where(
            Notification.attempt_id == row.id, Notification.purpose == 'exam_invite'
        ).order_by(Notification.id.desc()).limit(1))
        def utc(value):
            return value.replace(tzinfo=timezone.utc) if value else None
        return AttemptView(id=str(row.id), application_id=str(row.application_id), round_no=row.round_no,
                           evaluation_run_id=str(row.evaluation_run_id), paper_version_id=str(row.paper_version_id),
                           email_snapshot=row.email_snapshot, invite_status=row.invite_status, state=row.state,
                           valid_until=utc(row.valid_until), started_at=utc(row.started_at), deadline_at=utc(row.deadline_at),
                           objective_score=str(row.objective_score) if row.objective_score is not None else None,
                           current_score_report=str(row.current_score_report_id) if row.current_score_report_id else None,
                           version=row.row_version, notification_id=str(notice.id) if notice else None,
                           notification_status=notice.status if notice else None)

    def _manual(self, actor, application_id, cmd, paper_id=None):
        with self.evaluations.candidates.identity_write():
            with self.uow_factory() as uow:
                scope = self.evaluations.resource_scope(uow, application_id)

            def command(uow, fresh):
                mode = 'override' if isinstance(cmd, InvitationRequest) and cmd.manual_override else 'manual'
                row = self._issue(uow, application_id, cmd.evaluation_run_id, mode, fresh, cmd.reason, paper_id)
                return ResultRef('exam_attempt', row.id, 202)

            op = 'invitation.new_round' if paper_id is not None else 'invitation.issue'
            ref = self.execute(actor, 'exam.invite', scope, op,
                               {'application_id': application_id, **cmd.model_dump()}, command)
            with self.uow_factory() as uow:
                self.authorize(uow, actor, 'exam.invite', self.evaluations.resource_scope(uow, application_id))
                return self._view(uow, uow.session.get(ExamAttempt, ref.entity_id))

    def issue(self, actor, application_id: int, cmd: InvitationRequest) -> AttemptView:
        """Issue or replay the invitation for the current round."""
        return self._manual(actor, application_id, cmd)

    def new_round(self, actor, application_id: int, cmd: NewRoundRequest) -> AttemptView:
        """Create a separate round after the previous attempt is inactive."""
        return self._manual(actor, application_id, cmd, cmd.paper_version_id)

    def revoke(self, actor, attempt_id: int, reason: str, expected_version: int) -> AttemptView:
        """Revoke an unopened attempt and cancel an unsent notification."""
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise DomainError('INVALID_REASON', 422, '请输入撤销原因')
        with self.evaluations.candidates.identity_write():
            with self.uow_factory() as uow:
                row = uow.session.get(ExamAttempt, attempt_id)
                if row is None:
                    raise DomainError('RESOURCE_NOT_FOUND', 404, '考次不存在')
                scope = self.evaluations.resource_scope(uow, row.application_id)
            with self.transaction(actor, 'exam.invite', scope) as (uow, fresh):
                row = uow.session.get(ExamAttempt, attempt_id, with_for_update=True, populate_existing=True)
                if row.row_version != expected_version:
                    raise DomainError('VERSION_CONFLICT', 409, '考次已更新，请刷新')
                if row.state != 'not_started':
                    raise DomainError('INVITATION_REVOKE_BLOCKED', 409, '仅能撤销未开考的考次')
                if row.invite_status != 'revoked':
                    row.invite_status = 'revoked'
                    row.invitation_token_hash = None
                    notices = list(uow.session.scalars(select(Notification).where(
                        Notification.attempt_id == row.id
                    ).with_for_update()))
                    for notice in notices:
                        if notice.status == 'pending':
                            notice.status = 'cancelled'
                        event = uow.session.scalar(select(OutboxEvent).where(
                            OutboxEvent.event_key == notice.event_key
                        ).with_for_update())
                        if event is not None:
                            event.private_payload_ciphertext = None
                            if event.state == 'pending':
                                event.state = 'cancelled'
                    uow.session.add(RecruitmentEvent(application_id=row.application_id, event_type='invitation.revoked',
                                                     actor_id=fresh.user_id, content={'attempt_id': row.id, 'reason': reason.strip()}))
                    self.audit(uow, fresh, 'invitation.revoke', 'exam_attempt', row.id, {'reason': reason.strip()})
                uow.session.flush()
                return self._view(uow, row)

    def automatic_in(self, uow, run_id: int) -> AttemptView | None:
        """Issue inside the scheduler transaction after validating the current trigger."""
        run = uow.session.get(EvaluationRun, run_id)
        if run is None or run.invitation_mode != 'auto_allowed':
            return None
        try:
            row = self._issue(uow, run.application_id, run.id, 'automatic')
        except DomainError as error:
            if error.code not in {'INVITATION_BLOCKED', 'EVALUATION_SOURCE_STALE', 'EXAM_ROUND_EXISTS',
                                  'APPLICATION_NOT_ACTIVE', 'RESOURCE_NOT_FOUND'}:
                raise
            return None
        return self._view(uow, row)

    def issue_automatic(self, run_id: int) -> AttemptView | None:
        """Evaluate one committed match in its own short transaction."""
        with self.evaluations.candidates.identity_write(), self.uow_factory() as uow:
            view = self.automatic_in(uow, run_id)
            uow.commit()
            return view
