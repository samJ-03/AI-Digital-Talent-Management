"""Candidate-only exam input and output contracts."""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.assessment.schemas import CandidatePaperItem, InputModel


class StartExam(InputModel):
    """Require explicit acknowledgement of the exam instructions."""

    acknowledged: StrictBool


class ChoiceAnswer(InputModel):
    """Selection by frozen option key; an empty selection clears the answer."""

    selected_keys: list[Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,20}$')]] = Field(max_length=20)


class TextAnswer(BaseModel):
    """Plain text response to a short answer question."""

    model_config = ConfigDict(extra='forbid')
    text: str = Field(max_length=8000)


class AnswerSave(InputModel):
    """Reject fields outside the candidate answer and its expected revision."""

    answer: ChoiceAnswer | TextAnswer
    expected_revision: int = Field(strict=True, ge=0, le=4294967295)


class AnswerReceipt(BaseModel):
    """Confirm the saved revision so the next edit can use it."""

    paper_item_id: str
    revision: int
    saved_at: datetime
    server_time: datetime


class SavedAnswer(BaseModel):
    """Restore the candidate's own work on another page load."""

    paper_item_id: str
    answer: ChoiceAnswer | TextAnswer | None
    revision: int


class CandidateExamView(BaseModel):
    """Show exam information without questions before start or after time expires."""

    job_title: str
    paper_name: str
    duration_minutes: int
    valid_until: datetime
    state: str
    server_time: datetime
    instructions: str


class CandidatePaperView(BaseModel):
    """Expose only the frozen candidate-facing paper and its own answer rows."""

    attempt_id: str
    state: Literal['in_progress'] = 'in_progress'
    server_time: datetime
    deadline_at: datetime
    items: list[CandidatePaperItem]
    saved_answers: list[SavedAnswer]


class SubmissionReceipt(BaseModel):
    """Confirm receipt without exposing answer content or internal scores."""

    state: Literal['submitted', 'processing', 'completed']
    submitted_at: datetime
    submission_reason: Literal['manual', 'timeout']
