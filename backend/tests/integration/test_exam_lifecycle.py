"""Exercise candidate exam boundaries with MySQL and real T24 session bindings."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import delete, select

from app.assessment.code_store import CodeStore
from app.assessment.models.exams import ExamAnswer, ExamAttempt
from app.assessment.models.papers import PaperItem
from app.core.clock import Clock
from app.jobs.models import Job
from app.recruitment.models import Application
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent
from tests.integration.test_candidate_access import (
    candidates, delivery, entry, evaluations, exchange, generation, identity, imports,
    invitation, matching, merges, profiles,
)

API = '/api/v1/candidate/exam'


@pytest.fixture
def exam(entry):
    """Prepare a marked frozen question and establish a candidate cookie through T24."""
    fixture, _, attempt_id = entry
    client, _, factory, *_ = fixture
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        item = uow.session.scalar(select(PaperItem).where(PaperItem.paper_version_id == attempt.paper_version_id))
        item.options = [{'key': 'A', 'text': 'Option A', 'correct': True}, {'key': 'B', 'text': 'Option B'}]
        item.answer_key = {'selected_keys': ['A'], 'private': 'internal-answer-key'}
        item.rubric = {'private': 'internal-rubric'}
        item_id, invitation_digest = item.id, attempt.invitation_token_hash
        uow.commit()
    assert exchange(entry).status_code == 200
    runtime = client.app.state.identity
    codes = CodeStore(runtime.redis, runtime.settings.session_namespace)
    key, proof = codes.prepare_challenge(client.cookies.get('talent_verify'), '314159')
    assert codes.activate_challenge(attempt_id, invitation_digest, key, proof, 60)
    assert client.post('/api/v1/candidate/access/verify', json={'code': '314159'}).status_code == 200
    try:
        yield client, factory, attempt_id, item_id
    finally:
        with factory() as uow:
            uow.session.execute(delete(OutboxEvent).where(
                OutboxEvent.event_type == 'exam.grade', OutboxEvent.aggregate_id == attempt_id))
            uow.session.execute(delete(ExamAnswer).where(ExamAnswer.attempt_id == attempt_id))
            uow.commit()


def start(client):
    """Start or resume the same attempt."""
    return client.post(API + '/start', json={'acknowledged': True})


def save(client, item_id, revision=0, keys=('A',)):
    """Save one answer with an explicit compare-and-swap revision."""
    return client.put(f'{API}/answers/{item_id}',
                      json={'answer': {'selected_keys': list(keys)}, 'expected_revision': revision})


def force_due(factory, attempt_id):
    """Simulate elapsed time with no browser or clock monkeypatch."""
    with factory() as uow:
        uow.session.get(ExamAttempt, attempt_id).deadline_at = utc_naive(Clock().now()) - timedelta(seconds=1)
        uow.commit()


def test_start_twice_same_deadline(exam):
    client, _, _, _ = exam
    assert client.get(API).status_code == 200
    assert 'items' not in client.get(API).json()['data']
    assert client.post(API + '/start', json={'acknowledged': False}).status_code == 422
    initial = start(client)
    repeated = start(client)
    assert initial.status_code == repeated.status_code == 200
    assert initial.json()['data']['deadline_at'] == repeated.json()['data']['deadline_at']
    assert len(repeated.json()['data']['saved_answers']) == 1


def test_first_save_revision_zero(exam):
    client, _, _, item_id = exam
    assert start(client).json()['data']['saved_answers'][0]['revision'] == 0
    assert save(client, item_id).json()['data']['revision'] == 1
    assert client.get(API).json()['data']['saved_answers'][0]['answer'] == {'selected_keys': ['A']}
    assert save(client, item_id + 500000).status_code == 404
    assert save(client, item_id, 1, ('Z',)).status_code == 422


def test_save_conflict_409(exam):
    client, _, _, item_id = exam
    assert start(client).status_code == 200
    assert save(client, item_id).status_code == 200
    stale = save(client, item_id, 0, ('B',))
    assert stale.status_code == 409
    assert stale.json()['data'] == {'revision': 1, 'answer': {'selected_keys': ['A']}}


def test_candidates_never_get_answer_key(exam):
    client, _, _, _ = exam
    payload = start(client).json()['data']
    assert set(payload['items'][0]) == {'id', 'type', 'stem', 'options', 'max_score'}
    assert payload['items'][0]['options'][0] == {'key': 'A', 'text': 'Option A'}
    assert client.get(API).json()['data']['items'] == payload['items']
    response = client.post(API + '/submit')
    assert response.status_code == 200
    assert response.json()['data'] == client.get(API + '/receipt').json()['data']
    assert set(response.json()['data']) == {'state', 'submitted_at', 'submission_reason'}


def test_deadline_submit_without_browser(exam):
    from app.assessment.deadline_service import DeadlineService
    client, factory, attempt_id, item_id = exam
    assert start(client).status_code == 200
    assert save(client, item_id).status_code == 200
    force_due(factory, attempt_id)
    refused = save(client, item_id, 1, ('B',))
    assert refused.status_code == 409 and refused.json()['code'] == 'EXAM_DEADLINE_REACHED'
    assert DeadlineService(factory).submit_due(Clock().now(), 10) == 1
    assert client.get(API + '/receipt').json()['data']['submission_reason'] == 'timeout'
    with factory() as uow:
        answer = uow.session.scalar(select(ExamAnswer).where(ExamAnswer.attempt_id == attempt_id))
        assert answer.answer == {'selected_keys': ['A']} and answer.answer_revision == 1


def test_submit_vs_timeout_one_event(exam):
    from app.assessment.deadline_service import DeadlineService
    client, factory, attempt_id, _ = exam
    assert start(client).status_code == 200
    force_due(factory, attempt_id)
    gate = Barrier(2)

    def manual():
        gate.wait(timeout=5)
        return client.post(API + '/submit')

    def automatic():
        gate.wait(timeout=5)
        return DeadlineService(factory).submit_due(Clock().now(), 10)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(manual), pool.submit(automatic)
        response = a.result(timeout=15)
        assert b.result(timeout=15) in {0, 1}
    assert response.status_code == 200
    assert response.json()['data']['submission_reason'] == 'timeout'
    assert client.post(API + '/submit').json()['data'] == response.json()['data']
    with factory() as uow:
        events = uow.session.scalars(select(OutboxEvent).where(
            OutboxEvent.aggregate_id == attempt_id, OutboxEvent.event_type == 'exam.grade')).all()
        assert len(events) == 1
        assert events[0].payload_refs == {'attempt_id': attempt_id, 'submission_revision': 1}


@pytest.mark.parametrize('already_started', [False, True])
def test_closed_job_only_blocks_new_exam_start(exam, already_started):
    client, factory, attempt_id, item_id = exam
    if already_started:
        assert start(client).status_code == 200
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        app = uow.session.get(Application, attempt.application_id)
        uow.session.get(Job, app.job_id).status = 'closed'
        uow.commit()
    if already_started:
        assert start(client).status_code == 200
        assert save(client, item_id).status_code == 200
        assert client.post(API + '/submit').status_code == 200
    else:
        response = start(client)
        assert response.status_code == 409 and response.json()['code'] == 'EXAM_JOB_CLOSED'


def test_expired_unopened_is_no_show_without_grading_or_rejection(exam):
    from app.assessment.deadline_service import DeadlineService
    client, factory, attempt_id, _ = exam
    now = Clock().now()
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        attempt.valid_until = utc_naive(now - timedelta(seconds=1))
        uow.commit()
    assert start(client).status_code == 409
    assert DeadlineService(factory).expire_unopened(now, 10) == 1
    assert DeadlineService(factory).expire_unopened(now, 10) == 0
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        app = uow.session.get(Application, attempt.application_id)
        assert (attempt.state, attempt.invite_status, attempt.invitation_token_hash) == ('no_show', 'expired', None)
        assert app.stage == 'assessment' and app.ended_at is None
        assert uow.session.scalar(select(OutboxEvent.id).where(
            OutboxEvent.aggregate_id == attempt_id, OutboxEvent.event_type == 'exam.grade')) is None


def test_old_candidate_session_cannot_act_after_revocation(exam):
    client, factory, attempt_id, item_id = exam
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        attempt.invite_status, attempt.invitation_token_hash = 'revoked', None
        uow.commit()
    assert client.get(API).status_code == 401
    assert start(client).status_code == 401
    assert save(client, item_id).status_code == 401
    assert client.post(API + '/submit').status_code == 401


def test_multiple_choice_stores_only_unique_frozen_option_keys(exam):
    client, factory, _, item_id = exam
    with factory() as uow:
        uow.session.get(PaperItem, item_id).question_type = 'multiple_choice'
        uow.commit()
    assert start(client).status_code == 200
    assert save(client, item_id, 0, ('A', 'A')).status_code == 422
    assert save(client, item_id, 0, ('B', 'A')).status_code == 200
    assert client.get(API).json()['data']['saved_answers'][0]['answer'] == {'selected_keys': ['A', 'B']}


def test_short_answer_preserves_plain_text_and_refuses_html(exam):
    client, factory, _, item_id = exam
    with factory() as uow:
        item = uow.session.get(PaperItem, item_id)
        item.question_type, item.options = 'short_answer', None
        uow.commit()
    assert start(client).status_code == 200
    path = f'{API}/answers/{item_id}'
    plain = '  List<String>\n  if a < b:\n    return a'
    assert client.put(path, json={'answer': {'text': '<svg/onload=alert(1)>'},
                                  'expected_revision': 0}).status_code == 422
    assert client.put(path, json={'answer': {'text': '<script data-example="a < b"></script>'},
                                  'expected_revision': 0}).status_code == 422
    assert client.put(path, json={'answer': {'text': plain}, 'expected_revision': 0}).status_code == 200
    assert client.get(API).json()['data']['saved_answers'][0]['answer'] == {'text': plain}
