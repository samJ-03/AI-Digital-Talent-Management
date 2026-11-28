"""Candidate exam routes; IDs are derived from the T24 session, not request input."""
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request

from app.assessment.answer_service import AnswerService
from app.assessment.candidate_access_router import CANDIDATE_PATH, EXAM_COOKIE
from app.assessment.candidate_sessions import CandidateSessionStore
from app.assessment.exam_schemas import (
    AnswerReceipt, AnswerSave, CandidateExamView, CandidatePaperView, StartExam, SubmissionReceipt,
)
from app.assessment.exam_service import ExamService
from app.core.types import ApiEnvelope
from app.identity.router import check_origin

router = APIRouter(prefix=CANDIDATE_PATH + '/exam')


def exam_binding(request: Request):
    """Resolve Redis session credentials; each service rechecks SQL inside its own transaction."""
    runtime = request.app.state.identity
    sessions = CandidateSessionStore(runtime.redis, runtime.settings.session_namespace, runtime.uow_factory)
    return sessions.binding(request.cookies.get(EXAM_COOKIE, ''))


@router.get('', response_model=ApiEnvelope[CandidateExamView | CandidatePaperView])
def get_candidate_exam(request: Request, binding=Depends(exam_binding)):
    """API-067: view the current attempt, and restore work only while it is active."""
    view = ExamService(request.app.state.identity.uow_factory).get(binding)
    return ApiEnvelope(data=view, request_id=request.state.request_id)


@router.post('/start', response_model=ApiEnvelope[CandidatePaperView])
def start_candidate_exam(command: StartExam, request: Request, binding=Depends(exam_binding)):
    """API-068: acknowledge instructions and initialize the one exam clock."""
    check_origin(request)
    view = ExamService(request.app.state.identity.uow_factory).start(binding, command.acknowledged)
    return ApiEnvelope(data=view, request_id=request.state.request_id)


@router.put('/answers/{paper_item_id}', response_model=ApiEnvelope[AnswerReceipt])
def save_candidate_answer(paper_item_id: Annotated[int, Path(gt=0, le=18446744073709551615)],
                          command: AnswerSave, request: Request, binding=Depends(exam_binding)):
    """API-069: save a candidate-owned question against its current answer revision."""
    check_origin(request)
    view = AnswerService(request.app.state.identity.uow_factory).save(binding, paper_item_id, command)
    return ApiEnvelope(data=view, request_id=request.state.request_id)


@router.post('/submit', response_model=ApiEnvelope[SubmissionReceipt])
def submit_candidate_exam(request: Request, binding=Depends(exam_binding)):
    """API-070: freeze saved work once and return the receipt."""
    check_origin(request)
    view = ExamService(request.app.state.identity.uow_factory).submit(binding)
    return ApiEnvelope(data=view, request_id=request.state.request_id)


@router.get('/receipt', response_model=ApiEnvelope[SubmissionReceipt])
def get_candidate_receipt(request: Request, binding=Depends(exam_binding)):
    """API-071: show only submission status and timestamp."""
    view = ExamService(request.app.state.identity.uow_factory).receipt(binding)
    return ApiEnvelope(data=view, request_id=request.state.request_id)
