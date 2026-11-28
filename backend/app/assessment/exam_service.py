"""Start, resume, and submit the frozen paper associated with a candidate session."""
from datetime import timedelta, timezone

from sqlalchemy import select

from app.assessment.candidate_sessions import bound_attempt
from app.assessment.exam_schemas import CandidateExamView, CandidatePaperView, SavedAnswer
from app.assessment.models.exams import ExamAnswer
from app.assessment.models.papers import Paper, PaperItem, PaperVersion
from app.assessment.schemas import CandidatePaperItem
from app.assessment.submission import receipt_for, submit_once
from app.core.clock import Clock
from app.core.errors import DomainError
from app.jobs.models import Job
from app.runtime.job_service import utc_naive


def deadline_reached():
    """Report the authoritative server cutoff for candidate writes."""
    return DomainError('EXAM_DEADLINE_REACHED', 409, '考试时间已结束')


class ExamService:
    """Apply candidate ownership and server time on every exam operation."""

    def __init__(self, uow_factory, clock=None):
        self.uow_factory = uow_factory
        self.clock = clock or Clock()

    def get(self, binding):
        """Return metadata until start, then the active paper with saved answers."""
        with self.uow_factory() as uow:
            attempt, application = bound_attempt(uow.session, *binding)
            now = self.clock.now()
            if attempt.state == 'in_progress' and attempt.deadline_at and attempt.deadline_at > utc_naive(now):
                return self._paper(uow, attempt, self._items(uow, attempt), now)
            version = uow.session.get(PaperVersion, attempt.paper_version_id)
            paper = uow.session.get(Paper, version.paper_id)
            job = uow.session.get(Job, application.job_id)
            return CandidateExamView(job_title=job.title, paper_name=paper.name,
                                     duration_minutes=version.duration_minutes, state=attempt.state,
                                     valid_until=attempt.valid_until.replace(tzinfo=timezone.utc), server_time=now,
                                     instructions='开考后由服务端计时。到时自动收卷，只收录已保存的答案。')

    def start(self, binding, acknowledged):
        """Freeze the single start time and create revision-zero rows in one transaction."""
        if not acknowledged:
            raise DomainError('EXAM_ACK_REQUIRED', 422, '请先确认考试说明')
        with self.uow_factory() as uow:
            attempt, application = bound_attempt(uow.session, *binding, lock=True)
            if attempt.state not in {'not_started', 'in_progress'}:
                raise DomainError('EXAM_NOT_ACTIVE', 409, '当前考次不能开考')
            if attempt.state == 'not_started':
                opening = uow.session.get(Job, application.job_id, with_for_update=True, populate_existing=True)
                if opening.status == 'closed':
                    raise DomainError('EXAM_JOB_CLOSED', 409, '岗位已关闭，不能开始考试')
            now = self.clock.now()
            current = utc_naive(now)
            cutoff = attempt.valid_until if attempt.state == 'not_started' else attempt.deadline_at
            if cutoff is None or current >= cutoff:
                raise deadline_reached()
            items = self._items(uow, attempt)
            if attempt.state == 'not_started':
                version = uow.session.get(PaperVersion, attempt.paper_version_id)
                if version.status != 'published' or not items:
                    raise DomainError('EXAM_PAPER_UNAVAILABLE', 409, '冻结试卷不可用')
                attempt.state = 'in_progress'
                attempt.started_at = current
                attempt.deadline_at = current + timedelta(minutes=version.duration_minutes)
                uow.session.add_all([ExamAnswer(attempt_id=attempt.id, paper_item_id=item.id,
                                                answer_revision=0, saved_at=current) for item in items])
            result = self._paper(uow, attempt, items, now, current_read=True)
            uow.commit()
            return result

    def submit(self, binding):
        """Submit once; requests arriving at or after the cutoff count as timeout."""
        with self.uow_factory() as uow:
            attempt, _ = bound_attempt(uow.session, *binding, lock=True)
            now = utc_naive(self.clock.now())
            reason = 'timeout' if attempt.deadline_at and now >= attempt.deadline_at else 'manual'
            receipt = submit_once(uow, attempt, now, reason)
            uow.commit()
            return receipt

    def receipt(self, binding):
        """Read a candidate receipt without progressing the exam."""
        with self.uow_factory() as uow:
            attempt, _ = bound_attempt(uow.session, *binding)
            return receipt_for(attempt)

    @staticmethod
    def _items(uow, attempt):
        return list(uow.session.scalars(select(PaperItem).where(
            PaperItem.paper_version_id == attempt.paper_version_id).order_by(PaperItem.position_no)))

    @staticmethod
    def _paper(uow, attempt, items, now, current_read=False):
        stmt = select(ExamAnswer).where(ExamAnswer.attempt_id == attempt.id).order_by(ExamAnswer.paper_item_id)
        if current_read:
            # A concurrent start may have committed after this transaction's first snapshot.
            stmt = stmt.with_for_update(read=True)
        answers = uow.session.scalars(stmt)
        return CandidatePaperView(
            attempt_id=str(attempt.id), server_time=now, deadline_at=attempt.deadline_at.replace(tzinfo=timezone.utc),
            items=[CandidatePaperItem(id=str(item.id), type=item.question_type, stem=item.stem,
                                      options=[{'key': opt['key'], 'text': opt['text']}
                                               for opt in item.options] if item.options else None,
                                      max_score=item.max_score) for item in items],
            saved_answers=[SavedAnswer(paper_item_id=str(a.paper_item_id), answer=a.answer,
                                       revision=a.answer_revision) for a in answers],
        )
