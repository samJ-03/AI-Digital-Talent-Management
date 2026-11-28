"""HR commands for recruitment stages and private interview notes."""
from datetime import datetime, timezone
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from app.assessment.models.exams import ExamAttempt
from app.core.access import ActorContext
from app.core.clock import Clock
from app.core.errors import DomainError
from app.core.hr_service import HrServiceBase
from app.core.idempotency import ResultRef
from app.core.resource_scope import ResourceResolver
from app.recruitment.application_service import ApplicationView
from app.recruitment.models import Application, RecruitmentEvent
from app.recruitment.transitions import Stage, TERMINAL, TransitionPolicy
from app.runtime.job_service import utc_naive
from app.talents.identity_resolver import CanonicalResolver


class ReopenApplication(BaseModel):
    """Require an explicit reason and application version for reopening."""

    model_config = ConfigDict(extra='forbid')
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    expected_version: int = Field(ge=1, strict=True)


class StageTransition(ReopenApplication):
    """Move to a known recruitment stage from the version HR reviewed."""

    to_stage: Stage


class InterviewNote(BaseModel):
    """Append a bounded note and an unambiguous interview timestamp."""

    model_config = ConfigDict(extra='forbid')
    evaluation: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    interviewed_at: AwareDatetime


class RecruitmentEventView(BaseModel):
    """Expose one event only after checking its application's department scope."""

    id: str
    application_id: str
    event_type: str
    actor_id: str
    from_stage: str | None
    to_stage: str | None
    content: dict
    created_at: datetime


class RecruitmentService(HrServiceBase):
    """Record human actions and their audit in the same transaction."""

    def transition(self, actor: ActorContext, application_id: int, cmd: StageTransition) -> ApplicationView:
        """Advance or end one relationship without changing any other job."""
        return self._change(actor, application_id, cmd, cmd.to_stage, 'application.stage_transitioned')

    def reopen(self, actor: ActorContext, application_id: int, expected_version: int, reason: str) -> ApplicationView:
        """Return a terminal relationship to manual review without restarting automation."""
        cmd = ReopenApplication(expected_version=expected_version, reason=reason)
        return self._change(actor, application_id, cmd, 'hr_review', 'application.reopened')

    def add_interview_note(self, actor: ActorContext, application_id: int, cmd: InterviewNote) -> RecruitmentEventView:
        """Append the evaluation to private history and exclude its text from the audit."""
        operation = 'interview.note_added'
        content = {**cmd.model_dump(mode='json'),
                   'interviewed_at': cmd.interviewed_at.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}

        def append(uow, fresh, app):
            event = RecruitmentEvent(application_id=app.id, actor_id=fresh.user_id,
                                     event_type=operation, content=content)
            uow.session.add(event)
            uow.session.flush()
            self.audit(uow, fresh, operation, 'application', app.id, {'source_id': event.id})
            return ResultRef('recruitment_event', event.id, 200)

        ref = self._run(actor, application_id, operation, content, append)
        with self.uow_factory() as uow:
            self._authorize(uow, actor, application_id, 'recruitment.read')
            event = uow.session.get(RecruitmentEvent, ref.entity_id)
            return RecruitmentEventView(id=str(event.id), application_id=str(event.application_id),
                                        actor_id=str(event.actor_id), event_type=event.event_type,
                                        from_stage=event.from_stage, to_stage=event.to_stage,
                                        content=event.content, created_at=event.created_at.replace(tzinfo=timezone.utc))

    def _change(self, actor, application_id, cmd, target, operation):
        def update(uow, fresh, app):
            if app.row_version != cmd.expected_version:
                raise DomainError('VERSION_CONFLICT', 409, '招聘阶段已变化，请刷新后重试')
            now = utc_naive(Clock().now())
            current = app.stage
            active_exam = self._has_active_exam(uow, app, now)
            if operation == 'application.reopened':
                if current not in TERMINAL:
                    raise DomainError('STAGE_TRANSITION_BLOCKED', 409, '只可复开已结束的招聘关系')
                if active_exam:
                    raise DomainError('ACTIVE_EXAM', 409, '请先处理原考次，再复开招聘')
            else:
                TransitionPolicy().validate(current, target, active_exam)
            app.stage, app.ended_at = target, now if target in TERMINAL else None
            uow.session.add(RecruitmentEvent(application_id=app.id, actor_id=fresh.user_id,
                                             event_type=operation, from_stage=current, to_stage=target,
                                             content={'reason': cmd.reason}))
            self.audit(uow, fresh, operation, 'application', app.id, {'before': current, 'after': target})
            return ResultRef('application', app.id, 200)

        self._run(actor, application_id, operation, cmd.model_dump(), update)
        with self.uow_factory() as uow:
            self._authorize(uow, actor, application_id, 'recruitment.read')
            app = uow.session.get(Application, application_id)
            candidate_id = CanonicalResolver().resolve(uow, app.candidate_id).root_id
            return ApplicationView(id=str(app.id), job_id=str(app.job_id), candidate_id=str(candidate_id),
                                   stage=app.stage, version=app.row_version, task_ids=[],
                                   current_evaluation_id=str(app.current_evaluation_id) if app.current_evaluation_id else None)

    def _run(self, actor, application_id, operation, payload, command):
        if actor.actor_type != 'hr' or not {'recruitment.write', 'recruitment.read'} <= actor.permissions:
            raise DomainError('PERMISSION_DENIED', 403, '需要 HR 招聘权限')
        with self.uow_factory() as uow:
            scope = ResourceResolver().resolve(uow.session, 'application', application_id).scope

        def locked(uow, fresh):
            app = uow.session.get(Application, application_id, with_for_update=True, populate_existing=True)
            self._authorize(uow, fresh, application_id, 'recruitment.write')
            if app.relationship_state != 'active' or app.canonical_application_id is not None:
                raise DomainError('APPLICATION_NOT_ACTIVE', 409, '请在主应聘关系操作')
            return command(uow, fresh, app)

        return self.execute(actor, 'recruitment.write', scope, operation,
                            {'application_id': application_id, **payload}, locked, 'recruitment.read')

    def _authorize(self, uow, actor, application_id, permission):
        scope = ResourceResolver().resolve(uow.session, 'application', application_id).scope
        return self.authorize(uow, actor, permission, scope)

    @staticmethod
    def _has_active_exam(uow, app, now):
        # Invitation and candidate writes lock the application before its exam.
        attempts = uow.session.scalars(select(ExamAttempt).where(
            ExamAttempt.application_id == app.id).order_by(ExamAttempt.id).with_for_update())
        return any(attempt.is_active_at(now) for attempt in attempts)
