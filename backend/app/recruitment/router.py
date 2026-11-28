"""招聘关系入口：批量加入人才及 HR 人工决定。"""
from typing import Annotated

from fastapi import APIRouter,Depends,Header,Path,Request,Response
from app.core.types import ApiEnvelope
from app.identity.router import require_staff_write
from app.recruitment.application_service import ApplicationService,AddCandidates,ApplicationView
from app.recruitment.service import InterviewNote, RecruitmentEventView, RecruitmentService, ReopenApplication, StageTransition
router=APIRouter(prefix='/api/v1')
ApplicationId = Annotated[int, Path(gt=0, le=18446744073709551615)]

@router.post('/jobs/{job_id}/applications',status_code=202,response_model=ApiEnvelope[list[ApplicationView]])
def add_candidates(cmd: AddCandidates,request: Request,response: Response,job_id: int=Path(gt=0),idempotency_key: str|None=Header(default=None),actor=Depends(require_staff_write)):
    """新关系异步评估，已有规范关系复用且不重复自动触发。"""
    value=ApplicationService(request.app.state.identity.uow_factory,idempotency_key).add_candidates(actor,job_id,cmd.candidate_ids,cmd.source)
    response.headers['Cache-Control']='private, no-store'
    return ApiEnvelope(data=value,request_id=request.state.request_id)


@router.post('/applications/{id}/stage-transitions', response_model=ApiEnvelope[ApplicationView])
def transition(id: ApplicationId, cmd: StageTransition, request: Request, response: Response,
               idempotency_key: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """Accept a versioned HR stage change for one application."""
    service = RecruitmentService(request.app.state.identity.uow_factory, idempotency_key)
    value = service.transition(actor, id, cmd)
    response.headers['Cache-Control'] = 'private, no-store'
    return ApiEnvelope(data=value, request_id=request.state.request_id)


@router.post('/applications/{id}/reopen', response_model=ApiEnvelope[ApplicationView])
def reopen(id: ApplicationId, cmd: ReopenApplication, request: Request, response: Response,
           idempotency_key: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """Explicitly reopen a terminal relationship for manual review."""
    service = RecruitmentService(request.app.state.identity.uow_factory, idempotency_key)
    value = service.reopen(actor, id, cmd.expected_version, cmd.reason)
    response.headers['Cache-Control'] = 'private, no-store'
    return ApiEnvelope(data=value, request_id=request.state.request_id)


@router.post('/applications/{id}/interview-notes', response_model=ApiEnvelope[RecruitmentEventView])
def interview_note(id: ApplicationId, cmd: InterviewNote, request: Request, response: Response,
                   idempotency_key: str | None = Header(default=None), actor=Depends(require_staff_write)):
    """Append an interview evaluation inside the application's private scope."""
    service = RecruitmentService(request.app.state.identity.uow_factory, idempotency_key)
    value = service.add_interview_note(actor, id, cmd)
    response.headers['Cache-Control'] = 'private, no-store'
    return ApiEnvelope(data=value, request_id=request.state.request_id)
