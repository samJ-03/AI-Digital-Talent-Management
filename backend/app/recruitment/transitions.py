"""Rules for explicit human movement through the recruitment funnel."""
from typing import Literal, get_args

from app.core.errors import DomainError

Stage = Literal['evaluating', 'assessment', 'hr_review', 'interview_pending',
                'interview_passed', 'offer_pending', 'hired', 'rejected', 'withdrawn']
TERMINAL = frozenset({'hired', 'rejected', 'withdrawn'})
PROGRESSION = get_args(Stage)[:-2]


class TransitionPolicy:
    """Permit forward progression and explicit ending without rewriting exam history."""

    def validate(self, current: str, target: str, has_active_exam: bool) -> None:
        """Reject backwards moves, bypassed offers and progression past unfinished exams."""
        if current not in TERMINAL:
            if target in {'rejected', 'withdrawn'}:
                return
            if (target in PROGRESSION and PROGRESSION.index(target) > PROGRESSION.index(current)
                    and (target != 'hired' or current == 'offer_pending')):
                if has_active_exam and PROGRESSION.index(target) > PROGRESSION.index('assessment'):
                    raise DomainError('ACTIVE_EXAM', 409, '请先完成考次处理，再推进招聘')
                return
        raise DomainError('STAGE_TRANSITION_BLOCKED', 409, '当前招聘阶段不可执行此操作')
