"""Exercise the HR decision boundary with real API and isolated SQL fixtures."""
from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.assessment.invitation_service import InvitationService
from app.assessment.models.exams import ExamAttempt
from app.audit.models import AuditLog
from app.core.access import ActorContext
from app.core.errors import DomainError
from app.identity.models import Role
from app.jobs.models import Job
from app.recruitment.models import Application, RecruitmentEvent
from tests.integration.test_invitation_eligibility import (
    invitation, matching, evaluations, generation, profiles, merges, candidates, imports, identity, post_invite,
)
from tests.integration.test_identity import login


@pytest.fixture
def hiring(invitation):
    """Enable the recruitment permissions on the in-scope test HR role."""
    client, accounts, factory, aid, _, _, _ = invitation
    with factory() as uow:
        ids = accounts[4]
        role = uow.session.get(Role, ids['hr_role'])
        role.permission_codes = sorted(set(role.permission_codes) | {'recruitment.read', 'recruitment.write', 'profile.read'})
        app = uow.session.get(Application, aid)
        version = app.row_version
        job = Job(title='Another test role', department_id=ids['d2'], owner_hr_id=ids['other'],
                  headcount=1, status='open', auto_invite_enabled=False)
        uow.session.add(job)
        uow.session.flush()
        job_id = job.id
        uow.session.add(Application(candidate_id=app.candidate_id, job_id=job_id, source='talent_pool',
                                    stage='interview_pending', relationship_state='active'))
        uow.commit()
    yield client, accounts, factory, aid, version
    with factory() as uow:
        uow.session.execute(delete(RecruitmentEvent).where(RecruitmentEvent.application_id == aid,
                            RecruitmentEvent.event_type.in_([
                                'application.stage_transitioned', 'application.reopened', 'interview.note_added'])))
        uow.session.execute(delete(Application).where(Application.job_id == job_id))
        uow.session.execute(delete(Job).where(Job.id == job_id))
        uow.commit()


def post(client, aid, path, body, headers, key=None):
    """Send one versioned HR command with a retryable idempotency key."""
    return client.post(f'/api/v1/applications/{aid}/{path}', json=body,
                       headers={**headers, 'Idempotency-Key': key or token_hex(12)})


def change(version, target):
    """Build a valid human decision command."""
    return {'expected_version': version, 'to_stage': target, 'reason': 'HR decision'}


def test_no_ai_hire_action(hiring):
    from app.recruitment.service import RecruitmentService, StageTransition

    client, accounts, factory, aid, version = hiring
    body = change(version, 'hired')
    with TestClient(client.app) as outsider:
        assert post(outsider, aid, 'stage-transitions', body, {}).status_code == 401
        assert post(outsider, aid, 'stage-transitions', body, login(accounts, 'admin', outsider)).status_code == 403
    service = RecruitmentService(factory, token_hex(12))
    for actor in (ActorContext('system'), ActorContext('candidate', candidate_id=1, attempt_id=1)):
        with pytest.raises(DomainError) as error:
            service.transition(actor, aid, StageTransition.model_validate(body))
        assert error.value.code == 'PERMISSION_DENIED'
    headers = login(accounts, 'hr')
    assert post(client, aid, 'stage-transitions', body, headers).status_code == 409
    offered = post(client, aid, 'stage-transitions', change(version, 'offer_pending'), headers)
    assert offered.status_code == 200, offered.text
    hired = post(client, aid, 'stage-transitions', change(offered.json()['data']['version'], 'hired'), headers)
    assert hired.status_code == 200 and hired.json()['data']['stage'] == 'hired'


def test_hr_without_recruitment_grant_cannot_probe_application(hiring):
    client, accounts, factory, aid, version = hiring
    with factory() as uow:
        role = uow.session.get(Role, accounts[4]['hr_role'])
        role.permission_codes = sorted(set(role.permission_codes) - {'recruitment.write'})
        uow.commit()
    headers = login(accounts, 'other')
    assert post(client, aid, 'stage-transitions', change(version, 'rejected'), headers).status_code == 403
    assert post(client, 18446744073709551615, 'stage-transitions', change(version, 'rejected'), headers).status_code == 403


def test_rejection_job_specific_and_reopen_explicit_event(hiring, invitation):
    client, accounts, factory, aid, version = hiring
    _, _, _, _, run, _, settings = invitation
    headers = login(accounts, 'hr')
    key = token_hex(12)
    body = change(version, 'rejected')
    with factory() as uow:
        app = uow.session.get(Application, aid)
        others = dict(uow.session.execute(select(Application.id, Application.stage).where(
            Application.candidate_id == app.candidate_id, Application.job_id != app.job_id)).all())
        assert others
    first = post(client, aid, 'stage-transitions', body, headers, key)
    assert first.status_code == 200, first.text
    assert post(client, aid, 'stage-transitions', body, headers, key).status_code == 200
    assert post(client, aid, 'stage-transitions', change(version, 'withdrawn'), headers, key).status_code == 409
    service = InvitationService(factory, settings=settings)
    assert service.issue_automatic(run) is None
    current = first.json()['data']['version']
    assert post(client, aid, 'reopen', {'expected_version': version, 'reason': 'new evidence'}, headers).status_code == 409
    reopened = post(client, aid, 'reopen', {'expected_version': current, 'reason': 'new evidence'}, headers)
    assert reopened.status_code == 200 and reopened.json()['data']['stage'] == 'hr_review'
    assert service.issue_automatic(run) is None
    with factory() as uow:
        assert uow.session.get(Application, aid).ended_at is None
        assert {i: uow.session.get(Application, i).stage for i in others} == others
        events = list(uow.session.scalars(select(RecruitmentEvent).where(
            RecruitmentEvent.application_id == aid,
            RecruitmentEvent.event_type.in_(['application.stage_transitioned', 'application.reopened']))
            .order_by(RecruitmentEvent.id)))
        assert [(e.from_stage, e.to_stage) for e in events] == [('evaluating', 'rejected'), ('rejected', 'hr_review')]
        assert events[-1].content == {'reason': 'new evidence'}
        assert uow.session.scalar(select(ExamAttempt.id).where(ExamAttempt.application_id == aid)) is None


def test_private_note_not_shared(hiring):
    client, accounts, factory, aid, _ = hiring
    body = {'evaluation': 'Private interview evidence', 'interviewed_at': '2026-11-28T09:00:00+08:00'}
    headers = login(accounts, 'hr')
    with TestClient(client.app) as outsider:
        assert post(outsider, aid, 'interview-notes', body, login(accounts, 'other', outsider)).status_code == 404
    key = token_hex(12)
    result = post(client, aid, 'interview-notes', body, headers, key)
    assert result.status_code == 200, result.text
    note = result.json()['data']
    assert note['content']['evaluation'] == body['evaluation']
    assert note['content']['interviewed_at'] == '2026-11-28T01:00:00Z'
    assert post(client, aid, 'interview-notes', body, headers, key).json()['data']['id'] == note['id']
    with factory() as uow:
        candidate_id = uow.session.get(Application, aid).candidate_id
        audit = uow.session.scalar(select(AuditLog).where(
            AuditLog.entity_type == 'application', AuditLog.entity_id == aid, AuditLog.action == 'interview.note_added'))
        assert audit.change_summary == {'source_id': int(note['id'])}
    path = f'/api/v1/talents/{candidate_id}/profile'
    full = client.get(path)
    assert full.status_code == 200, full.text
    profile = full.json()['data']
    private = profile.pop('authorized_application_views')
    assert any(e['event_id'] == note['id'] for row in private for e in row['interview_events'])
    assert body['evaluation'] not in str(profile)
    with TestClient(client.app) as outsider:
        login(accounts, 'other', outsider)
        public = outsider.get(path)
        assert public.status_code == 200 and body['evaluation'] not in public.text


def test_active_exam_blocks_skip_but_survives_rejection(hiring, invitation):
    client, accounts, factory, aid, _ = hiring
    invited = post_invite(invitation)
    assert invited.status_code == 202, invited.text
    attempt_id = int(invited.json()['data']['id'])
    with factory() as uow:
        app = uow.session.get(Application, aid)
        assert app.stage == 'assessment'
        version = app.row_version
    headers = login(accounts, 'hr')
    assert post(client, aid, 'stage-transitions', change(version, 'interview_pending'), headers).status_code == 409
    assert post(client, aid, 'stage-transitions', change(version, 'rejected'), headers).status_code == 200
    with factory() as uow:
        assert uow.session.get(ExamAttempt, attempt_id).state == 'not_started'


def test_old_round_pending_review_blocks_new_round_and_stage(hiring, invitation):
    client, accounts, factory, aid, _ = hiring
    _, _, _, _, run, paper, _ = invitation
    invited = post_invite(invitation)
    assert invited.status_code == 202, invited.text
    with factory() as uow:
        attempt = uow.session.get(ExamAttempt, int(invited.json()['data']['id']))
        attempt.state = 'pending_review'
        app = uow.session.get(Application, aid)
        # Simulate a previous release accepting a second round before grading finished.
        app.current_round = 2
        uow.session.flush()
        version = app.row_version
        uow.commit()
    headers = login(accounts, 'hr')
    exam = post(client, aid, 'exam-rounds', {
        'evaluation_run_id': run, 'paper_version_id': paper, 'reason': 'Retest',
    }, headers)
    assert exam.status_code == 409, exam.text
    step = post(client, aid, 'stage-transitions', change(version, 'interview_pending'), headers)
    assert step.status_code == 409 and step.json()['code'] == 'ACTIVE_EXAM'


def test_one_transition_wins_for_the_same_version(hiring):
    client, accounts, _, aid, version = hiring
    headers = login(accounts, 'hr')
    barrier = Barrier(2)

    def send(target):
        barrier.wait(timeout=10)
        return post(client, aid, 'stage-transitions', change(version, target), headers).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, ['rejected', 'interview_pending'])) == [200, 409]
