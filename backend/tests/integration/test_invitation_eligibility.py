"""T22 qualification gates and manual exception rules."""
from dataclasses import replace
from decimal import Decimal

import pytest

from app.assessment.eligibility import InvitationEligibility, InvitationSnapshot


BASE = InvitationSnapshot(True, True, True, True, True, True, True, 'auto_allowed', 'pass', Decimal('80'), Decimal('75'))


@pytest.mark.parametrize('change', [
    {'job_open': False}, {'email_valid': False}, {'duplicate_clear': False},
    {'paper_ready': False}, {'mail_ready': False}, {'current': False},
    {'automation': False}, {'screening': 'unknown'}, {'screening': 'fail'},
    {'score': None}, {'score': Decimal('74.99')},
])
def test_all_gates_required(change):
    assert not InvitationEligibility().check(replace(BASE, **change), 'automatic').allowed


def test_reassessment_manual_only():
    assert not InvitationEligibility().check(replace(BASE, invitation_mode='manual_only'), 'automatic').allowed


def test_manual_override_cannot_bypass_technical_gate():
    snapshot = replace(BASE, screening='fail', score=None, automation=False)
    assert not InvitationEligibility().check(snapshot, 'manual').allowed
    assert InvitationEligibility().check(snapshot, 'override').allowed
    assert not InvitationEligibility().check(replace(snapshot, email_valid=False), 'override').allowed


def test_threshold_is_inclusive():
    assert InvitationEligibility().check(replace(BASE, score=BASE.threshold), 'automatic').allowed



from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex

from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import delete, func, select

from app.assessment.invitation_dispatch import InvitationDispatch
from app.assessment.invitation_service import InvitationService
from app.assessment.models.exams import ExamAttempt
from app.assessment.models.papers import Paper, PaperItem, PaperVersion
from app.core.clock import Clock
from app.evaluation.models import EvaluationRun
from app.identity.models import Role
from app.jobs.models import Job, JobVersion
from app.notifications.models import MailConfig, Notification
from app.recruitment.models import Application, RecruitmentEvent
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent
from app.talents.models import Candidate
from tests.integration.test_evaluation_runs import evaluations, generation, profiles, merges, candidates, imports, identity, start
from tests.integration.test_identity import login
from tests.integration.test_match_pipeline import matching, run_match


@pytest.fixture
def invitation(matching):
    """Use an actual isolated database and controlled AI, with no SMTP sends."""
    evaluation, _, _, _ = matching
    imports, factory, ids = evaluation
    client = imports[0][0]
    runtime = client.app.state.identity
    old_settings = runtime.settings
    runtime.settings = old_settings.model_copy(update={
        'encryption_key': SecretStr(Fernet.generate_key().decode()),
        'allowed_smtp_hosts': ['mailpit'],
    })
    with factory() as uow:
        s = uow.session
        role = s.get(Role, imports[0][4]['hr_role'])
        role.permission_codes = sorted(set(role.permission_codes) | {'exam.invite'})
        # The general evaluation fixture seeds historical results; this slice tests the first invitation.
        s.execute(delete(ExamAttempt).where(ExamAttempt.id.in_(ids['attempts'])))
        job = s.get(Job, ids['job'])
        paper = Paper(department_id=job.department_id, name='Invitation test', created_by=job.owner_hr_id)
        s.add(paper)
        s.flush()
        version = PaperVersion(paper_id=paper.id, version_no=1, duration_minutes=30, total_score=100, status='published')
        s.add(version)
        s.flush()
        s.add(PaperItem(paper_version_id=version.id, position_no=1, question_type='single_choice',
                        stem='Synthetic question', max_score=100))
        mail = MailConfig(revision_no=(s.scalar(select(func.max(MailConfig.revision_no))) or 0)+1,
                          smtp_host='mailpit', smtp_port=1025, tls_mode='none',
                          sender_address='sender@example.test', public_base_url='http://localhost:13000', state='active')
        s.add(mail)
        s.flush()
        job_version = s.get(JobVersion, ids['jv'])
        prior_paper, prior_threshold = job_version.paper_version_id, job_version.invite_threshold
        job_version.paper_version_id = version.id
        job_version.invite_threshold = 75
        job.auto_invite_enabled = True
        pid, vid, mid = paper.id, version.id, mail.id
        aid = ids['apps'][0]
        s.get(Application, aid).stage = 'evaluating'
        uow.commit()
    try:
        rid, match = run_match(matching)
        with factory() as uow:
            uow.session.get(EvaluationRun, rid).invitation_mode = 'auto_allowed'
            uow.commit()
        assert match.match(rid).state == 'valid'
        yield client, imports[0], factory, aid, rid, vid, runtime.settings
    finally:
        runtime.settings = old_settings
        with factory() as uow:
            s = uow.session
            attempts = list(s.scalars(select(ExamAttempt.id).where(ExamAttempt.application_id == aid)))
            notices = list(s.scalars(select(Notification.id).where(Notification.attempt_id.in_(attempts))))
            all_runs = select(EvaluationRun.id).where(EvaluationRun.application_id == aid)
            s.execute(delete(OutboxEvent).where(OutboxEvent.event_type == 'invitation.evaluate.requested',
                                                OutboxEvent.aggregate_id.in_(all_runs)))
            s.execute(delete(OutboxEvent).where(OutboxEvent.event_type == 'invite.scan', OutboxEvent.aggregate_id == ids['job']))
            s.execute(delete(OutboxEvent).where(OutboxEvent.event_type == 'notification.send', OutboxEvent.aggregate_id.in_(notices)))
            s.execute(delete(Notification).where(Notification.id.in_(notices)))
            s.execute(delete(ExamAttempt).where(ExamAttempt.id.in_(attempts)))
            s.execute(delete(RecruitmentEvent).where(RecruitmentEvent.application_id == aid,
                                                     RecruitmentEvent.event_type.in_(['invitation.issued','invitation.revoked'])))
            v = s.get(JobVersion, ids['jv'])
            v.paper_version_id, v.invite_threshold = prior_paper, prior_threshold
            s.get(Job, ids['job']).auto_invite_enabled = False
            s.get(Application, aid).current_round = 1
            s.flush()
            s.execute(delete(PaperItem).where(PaperItem.paper_version_id == vid))
            s.execute(delete(PaperVersion).where(PaperVersion.id == vid))
            s.execute(delete(Paper).where(Paper.id == pid))
            s.execute(delete(MailConfig).where(MailConfig.id == mid))
            uow.commit()


def post_invite(fixture, **body):
    client, identity, _, aid, rid, _, _ = fixture
    return client.post(f'/api/v1/applications/{aid}/invitations',
                       json={'evaluation_run_id': rid, 'reason': '合成邀考验证', **body},
                       headers={**login(identity, 'hr'), 'Idempotency-Key': token_hex(12)})


def test_two_workers_one_attempt(invitation):
    _, _, factory, aid, rid, _, settings = invitation
    service = InvitationService(factory, settings=settings)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(service.issue_automatic, [rid, rid]))
    assert sum(r is not None for r in results) == 1
    with factory() as uow:
        a = uow.session.scalar(select(ExamAttempt).where(ExamAttempt.application_id == aid))
        n = uow.session.scalar(select(Notification).where(Notification.attempt_id == a.id))
        out = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == n.event_key))
        assert out.payload_refs == {'attempt_id': a.id, 'notification_id': n.id, 'mode': 'automatic'}
        assert out.private_payload_ciphertext and out.expires_at == a.valid_until
        assert a.invitation_token_hash and out.private_payload_ciphertext != a.invitation_token_hash


def test_new_round_no_active_attempt_and_revoke(invitation):
    client, identity, factory, aid, rid, vid, _ = invitation
    first = post_invite(invitation)
    assert first.status_code == 202, first.text
    view = first.json()['data']
    assert 'token' not in first.text and view['notification_status'] == 'pending'
    assert post_invite(invitation).json()['data']['id'] == view['id']

    def new_round():
        return client.post(f'/api/v1/applications/{aid}/exam-rounds',
                           json={'evaluation_run_id': rid, 'paper_version_id': vid, 'reason': '重新考试'},
                           headers={**login(identity,'hr'), 'Idempotency-Key': token_hex(12)})

    assert new_round().status_code == 409
    revoked = client.post(f"/api/v1/exam-attempts/{view['id']}/revoke", json={'reason':'取消邀考'},
                          headers={**login(identity,'hr'), 'If-Match': first.headers['ETag']})
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()['data']['notification_status'] == 'cancelled'
    with factory() as uow:
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == f"exam-invite:{view['id']}"))
        assert event.private_payload_ciphertext is None and event.state == 'cancelled'
    second = new_round()
    assert second.status_code == 202, second.text
    assert second.json()['data']['round_no'] == 2


def test_new_pending_run_cannot_borrow_previous_score(invitation, matching):
    _, _, factory, aid, rid, _, settings = invitation
    evaluation = matching[0]
    assert start(evaluation, 'new-pending').status_code == 202
    assert InvitationService(factory, settings=settings).issue_automatic(rid) is None
    with factory() as uow:
        assert uow.session.scalar(select(ExamAttempt.id).where(ExamAttempt.application_id == aid)) is None


def test_enable_later_scan_and_no_revived_attempt(invitation):
    client, identity, factory, aid, rid, _, settings = invitation
    with factory() as uow:
        app = uow.session.get(Application, aid)
        job = uow.session.get(Job, app.job_id)
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == f'invitation-evaluation:{rid}'))
        assert event is not None
        event.state = 'cancelled'
        key = f'invite-scan-synthetic:{aid}'
        uow.session.add(OutboxEvent(event_type='invite.scan', aggregate_type='job', aggregate_id=job.id,
            event_key=key, payload_refs={'job_id':job.id, 'job_version_id':job.current_version_id},
            next_attempt_at=utc_naive(Clock().now())))
        uow.commit()
    dispatch = InvitationDispatch(settings, factory)
    dispatch.consume_due()
    with factory() as uow:
        a = uow.session.scalar(select(ExamAttempt).where(ExamAttempt.application_id == aid))
        assert a is not None
        attempt_id, version = a.id, a.row_version
    revoked = client.post(f'/api/v1/exam-attempts/{attempt_id}/revoke', json={'reason':'取消'},
                          headers={**login(identity,'hr'), 'If-Match':f'"{version}"'})
    assert revoked.status_code == 200, revoked.text
    with factory() as uow:
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == key))
        event.state = 'pending'
        uow.commit()
    dispatch.consume_due()
    with factory() as uow:
        rows = list(uow.session.scalars(select(ExamAttempt).where(ExamAttempt.application_id == aid)))
        assert len(rows)==1 and rows[0].invite_status == 'revoked'


def test_manual_override_requires_reason_and_valid_email(invitation, matching):
    _, _, factory, _, rid, _, _ = invitation
    assert post_invite(invitation, manual_override=True, reason='   ').status_code == 422
    with factory() as uow:
        run = uow.session.get(EvaluationRun, rid)
        run.screening_result, run.state = 'fail', 'screened_out'
        candidate = uow.session.get(Candidate, matching[0][2]['a'])
        candidate.email_valid = False
        uow.commit()
    assert post_invite(invitation, manual_override=True).status_code == 409
    with factory() as uow:
        uow.session.get(Candidate, matching[0][2]['a']).email_valid = True
        uow.commit()
    assert post_invite(invitation).status_code == 409
    response = post_invite(invitation, manual_override=True)
    assert response.status_code == 202, response.text
    with factory() as uow:
        assert uow.session.get(EvaluationRun, rid).screening_result == 'fail'
