"""Staff-only API-072 to API-075 for score review and version publication."""
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Request, Response

from app.assessment.grading_schemas import FormalScoreView, GradingView, ReviewCommand, ReviewView
from app.assessment.invitation_router import envelope
from app.assessment.invitation_schemas import ReasonCommand
from app.assessment.review_service import ScoreReviewService
from app.core.types import ApiEnvelope
from app.identity.router import expected_version, require_staff, require_staff_write

router = APIRouter(prefix='/api/v1')
ResourceId = Annotated[int, Path(gt=0, le=18446744073709551615)]


def service(request):
    """Use the app's normal transaction factory."""
    return ScoreReviewService(request.app.state.identity.uow_factory)


@router.get('/exam-attempts/{id}/grading', response_model=ApiEnvelope[GradingView])
def get_grading(id: ResourceId, request: Request, response: Response, actor=Depends(require_staff)):
    """Read private grading evidence and report history."""
    return envelope(request, response, service(request).get(actor, id))


@router.put('/exam-answers/{id}/review', response_model=ApiEnvelope[ReviewView])
def review_answer(id: ResourceId, cmd: ReviewCommand, request: Request, response: Response,
                  actor=Depends(require_staff_write)):
    """Save an HR score against the latest review revision."""
    return envelope(request, response, service(request).review(actor, id, cmd))


@router.post('/exam-attempts/{id}/finalize', response_model=ApiEnvelope[FormalScoreView])
def finalize_score(id: ResourceId, cmd: ReasonCommand, request: Request, response: Response,
                   if_match: str | None = Header(None), actor=Depends(require_staff_write)):
    """Publish a new immutable formal score for the current attempt version."""
    return envelope(request, response, service(request).finalize(actor, id, expected_version(if_match), cmd.reason))


@router.post('/exam-attempts/{id}/reopen-review', response_model=ApiEnvelope[GradingView])
def reopen_score_review(id: ResourceId, cmd: ReasonCommand, request: Request, response: Response,
                        if_match: str | None = Header(None), actor=Depends(require_staff_write)):
    """Reopen subjective scoring without changing prior reports or candidate answers."""
    return envelope(request, response, service(request).reopen(actor, id, expected_version(if_match), cmd.reason))
