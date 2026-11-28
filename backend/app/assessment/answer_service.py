"""Save one candidate answer with type validation and revision comparison."""
from html.parser import HTMLParser

from sqlalchemy import select

from app.assessment.candidate_sessions import bound_attempt
from app.assessment.exam_schemas import AnswerReceipt, ChoiceAnswer, TextAnswer
from app.assessment.exam_service import deadline_reached
from app.assessment.models.exams import ExamAnswer
from app.assessment.models.papers import PaperItem
from app.core.clock import Clock
from app.core.errors import DomainError
from app.runtime.job_service import utc_naive

class _ActiveMarkupCheck(HTMLParser):
    """Reject active markup as input; every consumer must still render answers as text."""

    active_tags = frozenset({'script', 'svg', 'math', 'iframe', 'object', 'embed', 'style', 'link', 'meta'})
    found = False

    def handle_starttag(self, tag, attrs):
        if tag in self.active_tags or any(name.startswith('on') or name == 'srcdoc' for name, _ in attrs):
            self.found = True

    @classmethod
    def contains_active_markup(cls, value: str) -> bool:
        check = cls(convert_charrefs=False)
        try:
            check.feed(value)
            check.close()
        except AssertionError:
            # HTMLParser can raise for malformed marked sections.
            return True
        return check.found


class AnswerService:
    """Serialize saves and submission on the same attempt row."""

    def __init__(self, uow_factory, clock=None):
        self.uow_factory = uow_factory
        self.clock = clock or Clock()

    def save(self, binding, item_id, command):
        """Change only the candidate's own answer if its revision still matches."""
        with self.uow_factory() as uow:
            attempt, _ = bound_attempt(uow.session, *binding, lock=True)
            now = self.clock.now()
            if attempt.deadline_at is not None and utc_naive(now) >= attempt.deadline_at:
                raise deadline_reached()
            if attempt.state != 'in_progress':
                raise DomainError('EXAM_NOT_ACTIVE', 409, '当前考次不可作答')
            item = uow.session.get(PaperItem, item_id)
            if item is None or item.paper_version_id != attempt.paper_version_id:
                raise DomainError('RESOURCE_NOT_FOUND', 404, '试题不存在')
            answer = uow.session.scalar(select(ExamAnswer).where(
                ExamAnswer.attempt_id == attempt.id, ExamAnswer.paper_item_id == item_id).with_for_update())
            if answer is None:
                raise DomainError('EXAM_PAPER_UNAVAILABLE', 409, '答卷不可用')
            if answer.answer_revision != command.expected_revision:
                raise DomainError('ANSWER_REVISION_CONFLICT', 409, '答案已在其他页面更新',
                                  {'revision': answer.answer_revision, 'answer': answer.answer})
            answer.answer = self._normalize(item, command.answer)
            answer.answer_revision += 1
            answer.saved_at = utc_naive(now)
            result = AnswerReceipt(paper_item_id=str(item_id), revision=answer.answer_revision,
                                   saved_at=now, server_time=now)
            uow.commit()
            return result

    @staticmethod
    def _normalize(item, value):
        invalid = DomainError('INVALID_ANSWER', 422, '答案内容与题型不匹配')
        if item.question_type == 'short_answer':
            if not isinstance(value, TextAnswer) or _ActiveMarkupCheck.contains_active_markup(value.text):
                raise invalid
            return {'text': value.text}
        if not isinstance(value, ChoiceAnswer):
            raise invalid
        keys = value.selected_keys
        allowed = {entry['key'] for entry in (item.options or [])}
        if len(keys) != len(set(keys)) or not set(keys) <= allowed:
            raise invalid
        if item.question_type == 'single_choice' and len(keys) > 1:
            raise invalid
        return {'selected_keys': sorted(keys)}
