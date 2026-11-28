"""Grade frozen submissions and publish immutable official score reports."""
from datetime import timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from app.assessment.grading_schemas import FormalScoreView
from app.assessment.models.exams import ExamAnswer, ExamAttempt
from app.assessment.models.grading import ScoreReport, ScoreReview
from app.assessment.models.papers import PaperItem
from app.assessment.objective_scorer import ObjectiveScorer
from app.audit.service import AuditEvent, AuditService
from app.core.access import ActorContext, ResourceScope
from app.core.clock import Clock
from app.core.errors import DomainError
from app.runtime.job_service import utc_naive


def attempt_for(session, attempt_id, *, lock=False):
    """Read the current exam row, using the same write lock as candidate submission."""
    attempt = session.get(ExamAttempt, attempt_id, with_for_update=lock, populate_existing=lock)
    if attempt is None:
        raise DomainError('RESOURCE_NOT_FOUND', 404, '考次不存在')
    return attempt


def answer_items(session, attempt, *, lock=False):
    """Read frozen items and their answer rows in paper order."""
    stmt = (select(ExamAnswer, PaperItem).join(PaperItem, PaperItem.id == ExamAnswer.paper_item_id)
            .where(ExamAnswer.attempt_id == attempt.id, PaperItem.paper_version_id == attempt.paper_version_id)
            .order_by(PaperItem.position_no))
    return session.execute(stmt.with_for_update() if lock else stmt).all()


def answered_subjective(answer, item):
    """Treat absent or whitespace-only short answers as deterministic zero."""
    return item.question_type == 'short_answer' and bool((answer.answer or {}).get('text', '').strip())


def require_complete_paper(session, attempt, items):
    """Refuse to publish a partial report if any frozen answer row is missing."""
    frozen_ids = set(session.scalars(select(PaperItem.id).where(
        PaperItem.paper_version_id == attempt.paper_version_id)))
    if not frozen_ids or {item.id for _, item in items} != frozen_ids:
        raise DomainError('EXAM_PAPER_UNAVAILABLE', 409, '冻结答卷不完整')


def formal_view(report, attempt):
    """Project scores without exposing candidate answers or model data."""
    return FormalScoreView(report_id=str(report.id), version_no=report.version_no, version=attempt.row_version,
                           objective_score=report.objective_score, subjective_score=report.subjective_score,
                           total_score=report.total_score, reason=report.reason,
                           item_score_snapshot={'items': (report.item_score_snapshot or {}).get('items', [])},
                           confirmed_at=report.created_at.replace(tzinfo=timezone.utc),
                           confirmed_by=str(report.confirmed_by) if report.confirmed_by is not None else None)


def publish_report(uow, attempt, items, actor, reason):
    """Append an official version while the caller holds the attempt lock."""
    if not items or any(a.final_score is None or a.review_state == 'pending' for a, _ in items):
        raise DomainError('SCORE_REVIEW_INCOMPLETE', 409, '还有题目未完成评分复核')
    session = uow.session
    require_complete_paper(session, attempt, items)
    reviewed = [a.id for a, _ in items if a.review_state == 'reviewed']
    revisions = {}
    if reviewed:
        history = session.scalars(select(ScoreReview).where(ScoreReview.answer_id.in_(reviewed))
                                  .order_by(ScoreReview.answer_id, ScoreReview.revision_no.desc()).with_for_update())
        for review in history:
            revisions.setdefault(review.answer_id, review.revision_no)
    latest = session.scalar(select(ScoreReport).where(ScoreReport.attempt_id == attempt.id)
                            .order_by(ScoreReport.version_no.desc()).limit(1).with_for_update())
    subjective = sum((a.final_score for a, i in items if i.question_type == 'short_answer'), Decimal('0'))
    objective = sum((a.final_score for a, i in items if i.question_type != 'short_answer'), Decimal('0'))
    report = ScoreReport(attempt_id=attempt.id, version_no=latest.version_no + 1 if latest else 1,
                         objective_score=objective, subjective_score=subjective, total_score=objective + subjective,
                         confirmed_by=actor.user_id, reason=reason,
                         item_score_snapshot={'items': [
                             {'answer_id': str(a.id), 'paper_item_id': str(i.id), 'type': i.question_type,
                              'score': str(a.final_score), 'max_score': str(i.max_score),
                              'review_state': a.review_state, 'review_revision': revisions.get(a.id)}
                             for a, i in items]})
    session.add(report)
    session.flush()
    attempt.state, attempt.current_score_report_id = 'finalized', report.id
    attempt.final_score, attempt.finalized_by = report.total_score, actor.user_id
    attempt.finalized_at = utc_naive(Clock().now())
    session.flush()
    return report


class GradingService:
    """Separate optional provider work from the lease-bound grading transaction."""

    def __init__(self, uow_factory, adviser=None):
        self.uow_factory = uow_factory
        self.adviser = adviser

    def prepare(self, attempt_id):
        """Collect only frozen, answered short responses before calling the optional adviser."""
        if self.adviser is None:
            return None
        with self.uow_factory() as uow:
            attempt = attempt_for(uow.session, attempt_id)
            if attempt.state != 'submitted' or attempt.submitted_at is None:
                return None
            inputs = [
                (a.id, a.answer_revision, a.answer['text'], i.stem, i.rubric, i.max_score)
                for a, i in answer_items(uow.session, attempt) if answered_subjective(a, i)
            ]
        if not inputs:
            return None
        try:
            return self.adviser(inputs)
        except DomainError:
            # A provider/config error must never delay deterministic grading or HR review.
            return None

    def finalize(self, uow, attempt_id, advice):
        """Apply deterministic grades, then either publish or enter HR review once."""
        attempt = attempt_for(uow.session, attempt_id, lock=True)
        if attempt.state in {'pending_review', 'finalized'} and attempt.submitted_at is not None:
            return attempt
        if attempt.state != 'submitted' or attempt.submitted_at is None:
            raise DomainError('EXAM_NOT_SUBMITTED', 409, '考试尚未交卷')
        items = answer_items(uow.session, attempt, lock=True)
        require_complete_paper(uow.session, attempt, items)
        scorer = ObjectiveScorer()
        objective = Decimal('0')
        pending = False
        suggestions = advice.current(uow, items) if advice is not None else {}
        for answer, item in items:
            if item.question_type != 'short_answer':
                answer.objective_score = answer.final_score = scorer.score(item, answer.answer)
                objective += answer.objective_score
            elif answered_subjective(answer, item):
                answer.review_state, answer.final_score = 'pending', None
                if (suggestion := suggestions.get(answer.id)) is not None:
                    answer.ai_suggested_score, answer.ai_reason, answer.ai_run_id = suggestion
                pending = True
            else:
                answer.final_score = Decimal('0')
        attempt.objective_score = objective
        if pending:
            attempt.state = 'pending_review'
        else:
            system = ActorContext('system')
            report = publish_report(uow, attempt, items, system, '客观题和未作答简答题按冻结规则评分')
            AuditService().append(uow, system, AuditEvent(
                'exam.finalize', ResourceScope('exam_attempt', id=attempt.id),
                {'version': report.version_no}, 'success', str(uuid4())))
        return attempt
