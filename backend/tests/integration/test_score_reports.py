"""Exercise the T25 handoff, HR rights and immutable grade revisions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import json
from threading import Barrier

import pytest
import httpx
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update

from app.assessment.models.exams import ExamAnswer, ExamAttempt
from app.assessment.models.grading import ScoreReport, ScoreReview
from app.assessment.models.papers import PaperItem
from app.ai_runtime.gateway import ModelGateway
from app.ai_runtime.models import AiRun, PromptVersion, WorkflowConfig
from app.core.clock import Clock
from app.core.errors import DomainError
from app.identity.models import Role
from app.runtime.job_service import BackgroundJobService, JobRunner, utc_naive
from app.runtime.models import BackgroundJob, OutboxEvent
from app.runtime.scheduler import LeaseRecovery
from tests.integration.test_exam_lifecycle import (
    API, entry, exam, delivery, invitation, matching, evaluations, generation,
    profiles, merges, candidates, imports, identity, save, start,
)
from tests.integration.test_identity import login


@pytest.fixture
def submitted(exam, identity):
    """Return a function preparing one frozen submitted examination."""
    client, factory, attempt_id, item_id = exam
    with factory() as uow:
        role = uow.session.get(Role, identity[4]['hr_role'])
        role.permission_codes = sorted(set(role.permission_codes) | {'exam.review'})
        uow.commit()

    def submit(kind='single_choice', answered=True):
        with factory() as uow:
            item = uow.session.get(PaperItem, item_id)
            item.question_type, item.max_score = kind, Decimal('5.00')
            if kind == 'short_answer':
                item.options, item.answer_key = None, None
                item.rubric = {'criteria': [{'name': 'Accuracy', 'weight': 100}]}
            uow.commit()
        assert start(client).status_code == 200
        if answered and kind == 'short_answer':
            assert client.put(f'{API}/answers/{item_id}', json={
                'answer': {'text': 'A concise answer.'}, 'expected_revision': 0,
            }).status_code == 200
        elif answered:
            assert save(client, item_id).status_code == 200
        assert client.post(API + '/submit').status_code == 200
        return attempt_id

    yield client, factory, submit
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        attempt.current_score_report_id = None
        uow.session.flush()
        answers = select(ExamAnswer.id).where(ExamAnswer.attempt_id == attempt_id)
        uow.session.execute(delete(ScoreReview).where(ScoreReview.answer_id.in_(answers)))
        uow.session.execute(delete(ScoreReport).where(ScoreReport.attempt_id == attempt_id))
        jobs = select(BackgroundJob.id).where(BackgroundJob.job_type == 'exam.grade',
                                             BackgroundJob.entity_id == attempt_id)
        uow.session.execute(delete(OutboxEvent).where(
            OutboxEvent.event_type == 'job.dispatch', OutboxEvent.aggregate_id.in_(jobs)))
        uow.session.execute(delete(BackgroundJob).where(BackgroundJob.id.in_(list(uow.session.scalars(jobs)))))
        uow.commit()


def grade(factory, attempt_id, adviser=None):
    """Run the real dispatcher and job runner, with optional controlled model behavior."""
    from app.assessment.grading_service import GradingService
    from app.assessment.grading_worker import GradeDispatch, GradeHandler

    dispatch = GradeDispatch(factory)
    assert dispatch.consume_due() >= 1
    with factory() as uow:
        job_id = uow.session.scalar(select(BackgroundJob.id).where(
            BackgroundJob.job_type == 'exam.grade', BackgroundJob.entity_id == attempt_id))
        assert job_id
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == f'dispatch:{job_id}:0'))
        assert event is not None and event.payload_refs == {'job_id': job_id} and event.event_type == 'job.dispatch'
    JobRunner(BackgroundJobService(factory), {'exam.grade': GradeHandler(GradingService(factory, adviser))}).execute(job_id)
    assert dispatch.consume_due() == 0
    with factory() as uow:
        assert uow.session.get(BackgroundJob, job_id).state == 'succeeded'


def test_submitted_exam_grades_once_and_candidate_sees_only_receipt(submitted):
    client, factory, submit = submitted
    attempt_id = submit()
    grade(factory, attempt_id)
    with factory() as uow:
        reports = list(uow.session.scalars(select(ScoreReport).where(ScoreReport.attempt_id == attempt_id)))
        assert len(reports) == 1 and reports[0].total_score == Decimal('5.00')
        assert reports[0].confirmed_by is None
    assert client.get(API + '/receipt').json()['data']['state'] == 'completed'
    assert set(client.get(API + '/receipt').json()['data']) == {'state', 'submitted_at', 'submission_reason'}


def test_blank_subjective_zero_no_review_needed(submitted):
    _, factory, submit = submitted
    attempt_id = submit('short_answer', answered=False)
    grade(factory, attempt_id)
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        assert attempt.state == 'finalized' and attempt.final_score == Decimal('0')


@pytest.mark.parametrize('mode', ['lifecycle', 'concurrent'])
def test_ai_failure_manual_review_and_immutable_versions(submitted, identity, mode):
    client, factory, submit = submitted
    attempt_id = submit('short_answer')
    path = f'/api/v1/exam-attempts/{attempt_id}'
    assert client.get(path + '/grading').status_code == 401

    def unavailable(*args):
        raise DomainError('MODEL_TRANSPORT_FAILED', 502, 'synthetic provider failure')

    grade(factory, attempt_id, unavailable)
    with TestClient(client.app) as wrong, TestClient(client.app) as hr:
        login(identity, 'other', wrong)
        assert wrong.get(path + '/grading').status_code == 404
        login(identity, 'admin', wrong)
        assert wrong.get(path + '/grading').status_code == 403
        assert wrong.get('/api/v1/exam-attempts/18446744073709551615/grading').status_code == 403
        headers = login(identity, 'hr', hr)
        initial = hr.get(path + '/grading')
        assert initial.status_code == 200
        view = initial.json()['data']
        assert view['state'] == 'pending_review'
        item, = view['items']
        assert item['ai_suggested_score'] is None and item['final_score'] is None
        review_path = f"/api/v1/exam-answers/{item['answer_id']}/review"
        def review(score, revision):
            return hr.put(review_path, json={'score': score, 'expected_revision': revision, 'reason': 'HR review'},
                          headers=headers)
        def action(name, version):
            return hr.post(path + '/' + name, json={'reason': 'HR confirmation'},
                           headers={**headers, 'If-Match': str(version)})
        assert action('finalize', view['version']).status_code == 409
        initial_revision = item['review_revision']
        assert review('5.01', initial_revision).status_code == 422
        first = review('3.00', initial_revision)
        assert first.status_code == 200
        assert review('4.00', initial_revision).status_code == 409
        version = first.json()['data']['version']
        old_revision = first.json()['data']['revision']
        if mode == 'concurrent':
            barrier = Barrier(2)
            def after_barrier(fn):
                barrier.wait(timeout=10)
                return fn()
            with ThreadPoolExecutor(2) as pool:
                review_result = pool.submit(after_barrier, lambda: review('4.00', old_revision))
                final_result = pool.submit(after_barrier, lambda: action('finalize', version))
                reviewed, finalized = review_result.result(), final_result.result()
            assert sorted([reviewed.status_code, finalized.status_code]) == [200, 409]
            if reviewed.status_code == 200:
                finalized = action('finalize', reviewed.json()['data']['version'])
                assert Decimal(finalized.json()['data']['total_score']) == Decimal('4')
            else:
                assert Decimal(finalized.json()['data']['total_score']) == Decimal('3')
            return
        same_score = review('3.00', old_revision)
        assert same_score.status_code == 200
        assert review('3.00', old_revision).status_code == 409
        version = same_score.json()['data']['version']
        old_revision = same_score.json()['data']['revision']
        first_formal = action('finalize', version)
        assert first_formal.status_code == 200
        assert review('4.00', old_revision).status_code == 409
        stale = action('reopen-review', version)
        assert stale.status_code == 409
        reopened = action('reopen-review', first_formal.json()['data']['version'])
        assert reopened.status_code == 200 and reopened.json()['data']['current_score_report'] is None
        assert action('finalize', reopened.json()['data']['version']).status_code == 409
        assert review('4.00', old_revision).status_code == 409
        revised = review('4.00', reopened.json()['data']['items'][0]['review_revision'])
        assert revised.status_code == 200
        second_formal = action('finalize', revised.json()['data']['version'])
        assert second_formal.status_code == 200
        history = hr.get(path + '/grading').json()['data']['report_history']
        assert [(r['version_no'], Decimal(r['item_score_snapshot']['items'][0]['score']),
                 r['item_score_snapshot']['items'][0]['review_revision']) for r in history] == [
            (2, Decimal('4'), 3), (1, Decimal('3'), 2)]
    with factory() as uow:
        reports = list(uow.session.scalars(select(ScoreReport).where(
            ScoreReport.attempt_id == attempt_id).order_by(ScoreReport.version_no)))
        assert [(r.version_no, r.total_score) for r in reports] == [
            (1, Decimal('3')), (2, Decimal('4'))]
        assert reports[0].item_score_snapshot != reports[1].item_score_snapshot


def test_expired_first_advice_lease_falls_back_to_manual_grading(submitted):
    from app.assessment.grading_service import GradingService
    from app.assessment.grading_worker import GradeDispatch, GradeHandler

    _, factory, submit = submitted
    attempt_id = submit('short_answer')
    assert GradeDispatch(factory).consume_due() >= 1
    with factory() as uow:
        job_id = uow.session.scalar(select(BackgroundJob.id).where(
            BackgroundJob.job_type == 'exam.grade', BackgroundJob.entity_id == attempt_id))
    calls = []

    def expire_lease(inputs):
        calls.append(len(inputs))
        with factory() as uow:
            uow.session.get(BackgroundJob, job_id).lease_until = utc_naive(Clock().now() - timedelta(seconds=1))
            uow.commit()

    runner = JobRunner(BackgroundJobService(factory), {'exam.grade': GradeHandler(GradingService(factory, expire_lease))})
    runner.execute(job_id)
    assert LeaseRecovery(factory).requeue_expired(Clock().now(), 1000) >= 1
    runner.execute(job_id)
    with factory() as uow:
        assert uow.session.get(BackgroundJob, job_id).state == 'succeeded'
        assert uow.session.get(ExamAttempt, attempt_id).state == 'pending_review'
    assert calls == [1]


@pytest.mark.parametrize('mode', ['valid', 'over_max', 'stale_config'])
def test_suggestions_are_grounded_bounded_and_never_official(submitted, matching, mode):
    from app.assessment.grade_advice import GradeAdviser, GradeDraft

    _, factory, submit = submitted
    _, existing_gateway, _, _ = matching
    attempt_id = submit('short_answer')
    with factory() as uow:
        session = uow.session
        flow = session.scalar(select(WorkflowConfig).where(WorkflowConfig.task_type == 'grade'))
        source = session.scalar(select(WorkflowConfig).where(WorkflowConfig.task_type == 'match'))
        fields = ('enabled', 'model_config_id', 'prompt_version_id', 'timeout_seconds', 'max_retries', 'config_revision')
        original = {key: getattr(flow, key) for key in fields}
        revision = session.scalar(select(func.max(PromptVersion.revision_no)).where(PromptVersion.task_type == 'grade'))
        prompt = PromptVersion(task_type='grade', revision_no=(revision or 0) + 1, status='published',
                               content='Grade according to the frozen rubric.', output_schema=GradeDraft.model_json_schema())
        session.add(prompt)
        session.flush()
        flow.enabled, flow.model_config_id, flow.prompt_version_id = True, source.model_config_id, prompt.id
        flow.timeout_seconds, flow.max_retries = 15, 0
        flow.config_revision += 1
        prompt_id = prompt.id
        uow.commit()
    calls = []

    def transport(request):
        body = json.loads(request.content)
        evidence = json.loads(body['messages'][1]['content'])['untrusted_evidence']
        answer = next(e for e in evidence if e['locator'] == 'answer')
        calls.append(evidence)
        assert {e['locator'] for e in evidence} == {'answer', 'frozen_item'}
        if mode == 'stale_config':
            with factory() as uow:
                flow = uow.session.scalar(select(WorkflowConfig).where(WorkflowConfig.task_type == 'grade'))
                flow.config_revision += 1
                uow.commit()
        result = {'items': [{'answer_id': answer['source_id'], 'score': '5.01' if mode == 'over_max' else '3.25',
                             'reason': 'Supported by the submitted wording.'}], 'citations': [answer]}
        return httpx.Response(200, json={'model': 'deepseek-flash', 'choices': [
            {'finish_reason': 'stop', 'message': {'content': json.dumps(result)}}]})

    try:
        grade(factory, attempt_id, GradeAdviser(factory, ModelGateway(
            factory, existing_gateway.cipher, httpx.MockTransport(transport))))
        assert len(calls) == 1
        with factory() as uow:
            row = uow.session.scalar(select(ExamAnswer).where(ExamAnswer.attempt_id == attempt_id))
            assert row.review_state == 'pending' and row.final_score is None
            if mode == 'valid':
                assert row.ai_suggested_score == Decimal('3.25') and row.ai_run_id is not None
                assert row.ai_reason['citations'][0]['quote'] == 'A concise answer.'
            else:
                assert row.ai_suggested_score is None and row.ai_run_id is None
    finally:
        with factory() as uow:
            session = uow.session
            session.execute(update(ExamAnswer).where(ExamAnswer.attempt_id == attempt_id).values(ai_run_id=None))
            session.execute(delete(AiRun).where(AiRun.prompt_version_id == prompt_id))
            flow = session.scalar(select(WorkflowConfig).where(WorkflowConfig.task_type == 'grade'))
            for key, value in original.items():
                setattr(flow, key, value)
            session.flush()
            session.execute(delete(PromptVersion).where(PromptVersion.id == prompt_id))
            uow.commit()
