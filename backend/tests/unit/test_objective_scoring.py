"""Verify scoring against frozen keys, independent of key order."""
from decimal import Decimal
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(('selected', 'expected'), [
    (['C', 'A'], '3.25'), (['A'], '0'), (['A', 'B', 'C'], '0'),
    (['A', 'A', 'C'], '0'), ([], '0'), (None, '0'),
])
def test_multiple_choice_all_or_nothing(selected, expected):
    from app.assessment.objective_scorer import ObjectiveScorer

    item = SimpleNamespace(question_type='multiple_choice', max_score=Decimal('3.25'),
                           answer_key={'selected_keys': ['A', 'C']})
    answer = {'selected_keys': selected} if selected is not None else None
    assert ObjectiveScorer().score(item, answer) == Decimal(expected)
