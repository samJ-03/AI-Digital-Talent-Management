"""Authorize and serialize human exam review and publication commands."""
from sqlalchemy import select

from app.assessment.grading_schemas import FrozenQuestion, GradingItem, GradingView, ReviewView
from app.assessment.grading_service import (
    answer_items, answered_subjective, attempt_for, formal_view, publish_report,
)
from app.assessment.models.exams import ExamAnswer
from app.assessment.models.grading import ScoreReport, ScoreReview
from app.core.errors import DomainError
from app.core.hr_service import HrServiceBase
from app.core.access import ResourceScope
from app.jobs.models import Job
from app.recruitment.models import Application


def score_scope(session, attempt):
    """Resolve private scoring access from the position, never the talent pool."""
    application = session.get(Application, attempt.application_id)
    job = session.get(Job, application.job_id) if application is not None else None
    if job is None:
        raise DomainError('RESOURCE_NOT_FOUND', 404, '考次不存在')
    return ResourceScope('exam_attempt', id=attempt.id, department_id=job.department_id)


def check_version(attempt, expected):
    """Compare an HR mutation with the current attempt ETag."""
    if attempt.row_version != expected:
        raise DomainError('VERSION_CONFLICT', 409, '考次已更新，请刷新')


class ScoreReviewService(HrServiceBase):
    """Share an attempt lock with automated grading and every review mutation."""

    @staticmethod
    def _staff_gate(actor, *permissions):
        # Coarse denial must not reveal whether a private exam identifier exists.
        if actor.actor_type != 'hr' or not set(permissions) <= actor.permissions:
            raise DomainError('PERMISSION_DENIED', 403, '无操作权限')

    def get(self, actor, attempt_id):
        """Return authorized grading details and past formal versions."""
        self._staff_gate(actor, 'exam.read')
        with self.uow_factory() as uow:
            attempt = attempt_for(uow.session, attempt_id)
            self.authorize(uow, actor, 'exam.read', score_scope(uow.session, attempt))
            return self._view(uow.session, attempt)

    def review(self, actor, answer_id, command):
        """Append a human short-answer revision and invalidate stale attempt writes."""
        self._staff_gate(actor, 'exam.review')
        with self.uow_factory() as lookup:
            attempt_id = lookup.session.scalar(select(ExamAnswer.attempt_id).where(ExamAnswer.id == answer_id))
        if attempt_id is None:
            raise DomainError('RESOURCE_NOT_FOUND', 404, '答案不存在')
        with self.uow_factory() as uow:
            s = uow.session
            attempt = attempt_for(s, attempt_id, lock=True)
            fresh = self.authorize(uow, actor, 'exam.review', score_scope(s, attempt))
            self._pending(attempt)
            pair = next(((a, i) for a, i in answer_items(s, attempt, lock=True) if a.id == answer_id), None)
            if pair is None:
                raise DomainError('RESOURCE_NOT_FOUND', 404, '答案不存在')
            answer, item = pair
            if not answered_subjective(answer, item) or command.score > item.max_score:
                raise DomainError('INVALID_REVIEW_SCORE', 422, '只能复核已作答简答题，分数不得超过该题满分')
            if answer.row_version != command.expected_revision:
                raise DomainError('REVIEW_REVISION_CONFLICT', 409, '复核已更新，请刷新')
            prior = s.scalar(select(ScoreReview).where(ScoreReview.answer_id == answer.id)
                             .order_by(ScoreReview.revision_no.desc()).limit(1).with_for_update())
            revision = prior.revision_no if prior is not None else 0
            s.add(ScoreReview(answer_id=answer.id, reviewer_id=fresh.user_id, revision_no=revision + 1,
                              score=command.score, reason=command.reason,
                              previous_score=prior.score if prior else None))
            answer.final_score, answer.review_state = command.score, 'reviewed'
            answer.row_version += 1
            # A changed single-item score must also invalidate a parallel finalize request.
            attempt.row_version += 1
            self.audit(uow, fresh, 'exam.review', 'exam_answer', answer.id, {'revision': revision + 1})
            s.flush()
            result = ReviewView(answer_id=str(answer.id), score=command.score, revision=answer.row_version,
                                version=attempt.row_version)
            uow.commit()
            return result

    def finalize(self, actor, attempt_id, version, reason):
        """Publish a formal report only after every scored item has a final value."""
        self._staff_gate(actor, 'exam.review')
        with self.uow_factory() as uow:
            attempt = attempt_for(uow.session, attempt_id, lock=True)
            fresh = self.authorize(uow, actor, 'exam.review', score_scope(uow.session, attempt))
            check_version(attempt, version)
            self._pending(attempt)
            report = publish_report(uow, attempt, answer_items(uow.session, attempt, lock=True), fresh, reason)
            self.audit(uow, fresh, 'exam.finalize', 'exam_attempt', attempt.id,
                       {'version': report.version_no})
            result = formal_view(report, attempt)
            uow.commit()
            return result

    def reopen(self, actor, attempt_id, version, reason):
        """Invalidate the current formal pointer and require new human reviews, preserving history."""
        self._staff_gate(actor, 'exam.review', 'exam.read')
        with self.uow_factory() as uow:
            s = uow.session
            attempt = attempt_for(s, attempt_id, lock=True)
            scope = score_scope(s, attempt)
            fresh = self.authorize(uow, actor, 'exam.review', scope)
            self.authorize(uow, fresh, 'exam.read', scope)
            check_version(attempt, version)
            if attempt.state != 'finalized' or attempt.current_score_report_id is None:
                raise DomainError('EXAM_REOPEN_BLOCKED', 409, '只有已正式确认的成绩可重开复核')
            items = [a for a, i in answer_items(s, attempt, lock=True) if answered_subjective(a, i)]
            if not items:
                raise DomainError('EXAM_REOPEN_BLOCKED', 409, '没有已作答简答题需要人工复核')
            report_id = attempt.current_score_report_id
            for answer in items:
                answer.final_score, answer.review_state = None, 'pending'
                answer.row_version += 1
            attempt.state, attempt.current_score_report_id = 'pending_review', None
            attempt.final_score = attempt.finalized_at = attempt.finalized_by = None
            self.audit(uow, fresh, 'exam.reopen_review', 'exam_attempt', attempt.id,
                       {'source_id': str(report_id), 'reason': reason})
            s.flush()
            result = self._view(s, attempt)
            uow.commit()
            return result

    @staticmethod
    def _pending(attempt):
        if attempt.state != 'pending_review':
            raise DomainError('EXAM_REVIEW_NOT_OPEN', 409, '考次不在人工复核阶段')

    @staticmethod
    def _view(session, attempt):
        items = []
        if attempt.submitted_at is not None:
            pairs = answer_items(session, attempt)
            items = [GradingItem(answer_id=str(a.id), answer=a.answer,
                                 question=FrozenQuestion(id=str(i.id), type=i.question_type, stem=i.stem,
                                                         options=i.options, answer_key=i.answer_key, rubric=i.rubric),
                                 max_score=i.max_score, objective_score=a.objective_score,
                                 ai_suggested_score=a.ai_suggested_score, ai_reason=a.ai_reason,
                                 final_score=a.final_score, review_state=a.review_state,
                                 review_revision=a.row_version) for a, i in pairs]
        history = list(session.scalars(select(ScoreReport).where(ScoreReport.attempt_id == attempt.id)
                                       .order_by(ScoreReport.version_no.desc())))
        return GradingView(attempt_id=str(attempt.id), state=attempt.state, version=attempt.row_version, items=items,
                           current_score_report=next((formal_view(r, attempt) for r in history
                                                      if r.id == attempt.current_score_report_id), None),
                           report_history=[formal_view(r, attempt) for r in history])
