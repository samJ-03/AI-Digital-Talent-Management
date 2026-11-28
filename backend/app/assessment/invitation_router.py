"""HR invitation endpoints; neither token nor delivery secrets reach the response."""
from fastapi import APIRouter, Depends, Header, Path, Request, Response

from app.assessment.invitation_schemas import AttemptView, InvitationRequest, NewRoundRequest, NotificationView, ReasonCommand
from app.assessment.invitation_service import InvitationService
from app.assessment.resend_service import InvitationResendService
from app.core.types import ApiEnvelope
from app.identity.router import expected_version, require_staff_write

router = APIRouter(prefix='/api/v1')


def service(request, key=None):
    """Use the application's scoped transaction factory and configuration."""
    runtime = request.app.state.identity
    return InvitationService(runtime.uow_factory, key, runtime.settings)


def envelope(request, response, value):
    """Disable caching of private HR projections and expose the row revision."""
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['ETag'] = f'"{value.version}"'
    return ApiEnvelope(data=value, request_id=request.state.request_id)


@router.post('/applications/{application_id}/invitations', status_code=202, response_model=ApiEnvelope[AttemptView])
def issue(cmd: InvitationRequest, request: Request, response: Response, application_id: int = Path(gt=0),
          idempotency_key: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """API-059: prepare a single attempt and its delivery request."""
    return envelope(request, response, service(request, idempotency_key).issue(actor, application_id, cmd))


@router.post('/exam-attempts/{attempt_id}/resend', status_code=202, response_model=ApiEnvelope[NotificationView])
def resend(cmd: ReasonCommand, request: Request, response: Response, attempt_id: int = Path(gt=0),
           idempotency_key: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """API-061: explicitly replace the candidate link and queue another delivery."""
    runtime = request.app.state.identity
    value = InvitationResendService(runtime.uow_factory, idempotency_key, runtime.settings).resend(actor, attempt_id, cmd.reason)
    response.headers['Cache-Control'] = 'private, no-store'
    return ApiEnvelope(data=value, request_id=request.state.request_id)


@router.post('/exam-attempts/{attempt_id}/revoke', response_model=ApiEnvelope[AttemptView])
def revoke(cmd: ReasonCommand, request: Request, response: Response, attempt_id: int = Path(gt=0),
           if_match: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """API-062: revoke a link using the HR-visible row version."""
    return envelope(request, response, service(request).revoke(actor, attempt_id, cmd.reason, expected_version(if_match)))


@router.post('/applications/{application_id}/exam-rounds', status_code=202, response_model=ApiEnvelope[AttemptView])
def new_round(cmd: NewRoundRequest, request: Request, response: Response, application_id: int = Path(gt=0),
              idempotency_key: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """API-063: record an explicit new exam round without replacing history."""
    return envelope(request, response, service(request, idempotency_key).new_round(actor, application_id, cmd))
