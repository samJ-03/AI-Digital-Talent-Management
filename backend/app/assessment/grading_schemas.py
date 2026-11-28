"""Private HR grading requests and score report projections."""
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.assessment.invitation_schemas import ReasonCommand


class ReviewCommand(ReasonCommand):
    """Compare the current review revision and record a reasoned human score."""

    score: Decimal = Field(ge=0, max_digits=6, decimal_places=2)
    expected_revision: int = Field(strict=True, ge=0, le=4294967295)


class ReviewView(BaseModel):
    """Return the next answer review revision and the updated attempt version."""

    answer_id: str
    revision: int
    version: int
    score: Decimal


class FrozenItemScore(BaseModel):
    """The original per-item score from this published version."""

    answer_id: str
    paper_item_id: str
    type: str
    score: Decimal
    max_score: Decimal
    review_state: str
    review_revision: int | None


class ItemScoreSnapshot(BaseModel):
    """Freeze the complete list of scored items and their review history references."""

    items: list[FrozenItemScore]


class FormalScoreView(BaseModel):
    """Represent an immutable official score; version is the attempt's current ETag."""

    report_id: str
    version_no: int
    version: int
    objective_score: Decimal
    subjective_score: Decimal
    total_score: Decimal
    confirmed_by: str | None
    confirmed_at: datetime
    reason: str
    item_score_snapshot: ItemScoreSnapshot


class FrozenQuestion(BaseModel):
    """The question and scoring criteria used at submission time."""

    id: str
    type: Literal['single_choice', 'multiple_choice', 'short_answer']
    stem: str
    options: list[dict] | None
    answer_key: dict | None
    rubric: dict | None


class GradingItem(BaseModel):
    """Expose private evidence only to HR with permission on this position."""

    answer_id: str
    question: FrozenQuestion
    answer: dict | None
    max_score: Decimal
    objective_score: Decimal | None
    ai_suggested_score: Decimal | None
    ai_reason: dict | None
    final_score: Decimal | None
    review_state: str
    review_revision: int


class GradingView(BaseModel):
    """Present the attempt, its items and official report history to scoped HR."""

    attempt_id: str
    state: str
    version: int
    items: list[GradingItem]
    current_score_report: FormalScoreView | None
    report_history: list[FormalScoreView]
