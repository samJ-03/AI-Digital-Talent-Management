"""HR-only invitation commands and response projection."""
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator


class ReasonCommand(BaseModel):
    """Require a meaningful reason before executing any invitation command."""

    model_config = ConfigDict(extra='forbid')
    reason: str = Field(min_length=1, max_length=500)

    @field_validator('reason')
    @classmethod
    def require_reason(cls, value: str) -> str:
        """Reject whitespace-only audit explanations."""
        if not value.strip():
            raise ValueError('请输入操作原因')
        return value.strip()


class InvitationRequest(ReasonCommand):
    """Invite against the caller's expected current evaluation."""

    evaluation_run_id: PositiveInt
    manual_override: bool = False


class NewRoundRequest(ReasonCommand):
    """Explicitly choose a published paper for a subsequent round."""

    paper_version_id: PositiveInt
    evaluation_run_id: PositiveInt


class AttemptView(BaseModel):
    """Authorized exam projection without token or encrypted payload."""

    id: str
    application_id: str
    round_no: int
    evaluation_run_id: str
    paper_version_id: str
    email_snapshot: str
    invite_status: str
    state: str
    valid_until: datetime
    started_at: datetime | None
    deadline_at: datetime | None
    objective_score: str | None
    current_score_report: str | None
    version: int
    notification_id: str | None
    notification_status: str | None
