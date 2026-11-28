"""Public candidate endpoints with a cookie namespace independent of staff login."""
from datetime import datetime

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.assessment.access_service import CandidateAccessService
from app.assessment.candidate_sessions import CandidateSessionStore
from app.core.types import ApiEnvelope
from app.identity.router import check_origin

VERIFY_COOKIE = 'talent_verify'
EXAM_COOKIE = 'talent_exam'
CANDIDATE_PATH = '/api/v1/candidate'
VERIFY_PATH = CANDIDATE_PATH + '/access'
router = APIRouter(prefix=VERIFY_PATH)


class EmptyCommand(BaseModel):
    """Reject any caller-selected recipient, attempt or candidate ID."""

    model_config = ConfigDict(extra='forbid')


class ExchangeCommand(EmptyCommand):
    """An invitation token copied from the link fragment into a POST body."""

    invitation_token: str = Field(pattern=r'^[A-Za-z0-9_-]{43}$')


class VerifyCommand(EmptyCommand):
    """A six-digit email verification code, including any leading zero."""

    code: str = Field(pattern=r'^[0-9]{6}$')


class VerificationContext(BaseModel):
    """Public metadata without the opaque cookie or full email address."""

    id: str
    masked_email: str
    expires_at: datetime


class ExamSessionView(BaseModel):
    """Minimal candidate session projection; no paper content before exam start."""

    attempt_id: str
    state: str


class Ack(BaseModel):
    """Report that a verification message was queued."""

    acknowledged: bool = True


def cookie_options(request, path):
    """Require HTTPS in production and restrict candidate cookies to candidate endpoints."""
    return dict(httponly=True, secure=request.app.state.identity.settings.environment == 'production',
                samesite='strict', path=path)


def require_candidate(request: Request):
    """Supply the authenticated candidate actor to the upcoming exam routers."""
    runtime = request.app.state.identity
    return CandidateSessionStore(runtime.redis, runtime.settings.session_namespace, runtime.uow_factory).require(
        request.cookies.get(EXAM_COOKIE, ''))


@router.post('/exchange', response_model=ApiEnvelope[VerificationContext])
def exchange(cmd: ExchangeCommand, request: Request, response: Response):
    """API-064: accept the email link and return masked verification metadata."""
    check_origin(request)
    value, ttl, context = CandidateAccessService(request.app.state.identity).exchange(
        cmd.invitation_token, request.cookies.get(VERIFY_COOKIE, ''))
    response.set_cookie(VERIFY_COOKIE, value, max_age=ttl, **cookie_options(request, VERIFY_PATH))
    return ApiEnvelope(data=VerificationContext(**context), request_id=request.state.request_id)


@router.post('/send-code', status_code=202, response_model=ApiEnvelope[Ack])
def send_code(request: Request, cmd: EmptyCommand | None = None):
    """API-065: enqueue one code for the frozen email using the verification cookie."""
    check_origin(request)
    CandidateAccessService(request.app.state.identity).send_code(request.cookies.get(VERIFY_COOKIE, ''))
    return ApiEnvelope(data=Ack(), request_id=request.state.request_id)


@router.post('/verify', response_model=ApiEnvelope[ExamSessionView])
def verify(cmd: VerifyCommand, request: Request, response: Response):
    """API-066: consume the code and set an exam-only session cookie."""
    check_origin(request)
    credential, view = CandidateAccessService(request.app.state.identity).verify(
        request.cookies.get(VERIFY_COOKIE, ''), cmd.code)
    response.set_cookie(EXAM_COOKIE, credential, max_age=CandidateSessionStore.TTL,
                        **cookie_options(request, CANDIDATE_PATH))
    response.delete_cookie(VERIFY_COOKIE, **cookie_options(request, VERIFY_PATH))
    return ApiEnvelope(data=ExamSessionView(**view), request_id=request.state.request_id)
