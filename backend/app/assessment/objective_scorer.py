"""Score choice answers against immutable paper items, without model or DB access."""
from decimal import Decimal


class ObjectiveScorer:
    """A single or multiple choice answer earns full credit only for an exact set."""

    def score(self, item, answer) -> Decimal:
        """Return full points for the frozen key, or zero for every other selection."""
        if item.question_type not in {'single_choice', 'multiple_choice'}:
            raise ValueError('Objective scorer requires a choice item')
        keys = (item.answer_key or {}).get('selected_keys')
        if not keys:
            raise ValueError('Frozen choice item has no answer key')
        selected = (answer or {}).get('selected_keys', [])
        return item.max_score if sorted(selected) == sorted(keys) else Decimal('0')
