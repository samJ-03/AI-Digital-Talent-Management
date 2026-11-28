"""T23 end-to-end delivery, including ambiguous SMTP acceptance."""
from datetime import timedelta
from hashlib import sha256
from secrets import token_hex
import re

import httpx
import pytest
from sqlalchemy import delete, select

from app.assessment.invitation_service import InvitationService
from app.assessment.models.exams import ExamAttempt
from app.core.clock import Clock
from app.jobs.models import Job
from app.notifications.models import Notification
from app.notifications.smtp_adapter import DeliveryResult, SmtpAdapter
from app.recruitment.models import Application, RecruitmentEvent
from app.runtime.job_service import BackgroundJobService, JobRunner, utc_naive
from app.runtime.scheduler import LeaseRecovery
from app.runtime.models import BackgroundJob, OutboxEvent
from tests.integration.test_invitation_eligibility import (
    candidates, evaluations, generation, identity, imports, invitation, matching, merges, profiles, post_invite,
)
from tests.integration.test_identity import login


@pytest.fixture
def delivery(invitation):
    """Remove only jobs and events created by this synthetic application."""
    _, _, factory, aid, *_ = invitation
    try:
        yield invitation
    finally:
        with factory() as uow:
            s = uow.session
            attempts = select(ExamAttempt.id).where(ExamAttempt.application_id == aid)
            notices = select(Notification.id).where(Notification.attempt_id.in_(attempts))
            jobs = list(s.scalars(select(BackgroundJob.id).where(
                BackgroundJob.job_type == 'notification.send', BackgroundJob.entity_id.in_(notices))))
            s.execute(delete(OutboxEvent).where(
                OutboxEvent.event_type == 'job.dispatch', OutboxEvent.aggregate_id.in_(jobs)))
            s.execute(delete(BackgroundJob).where(BackgroundJob.id.in_(jobs)))
            s.execute(delete(RecruitmentEvent).where(RecruitmentEvent.application_id == aid,
                                                     RecruitmentEvent.event_type == 'invitation.resent'))
            uow.commit()


def run_delivery(fixture, notice_id, adapter=None):
    """Exercise persisted enqueue and the real lease/worker path."""
    from app.notifications.worker import NotificationDispatch, NotificationSendHandler
    _, _, factory, _, _, _, settings = fixture
    assert NotificationDispatch(factory).consume_due() >= 1
    NotificationDispatch(factory).consume_due()
    with factory() as uow:
        job = uow.session.scalars(select(BackgroundJob).where(
            BackgroundJob.job_type == 'notification.send', BackgroundJob.entity_id == notice_id)).one()
        assert job.input_refs == {'notification_id': notice_id}
        job_id = job.id
    runner = JobRunner(BackgroundJobService(factory), {
        'notification.send': NotificationSendHandler(factory, settings, adapter),
    })
    runner.execute(job_id)
    runner.execute(job_id)


def test_pause_before_send_revokes(delivery):
    _, _, factory, aid, rid, _, settings = delivery
    attempt = InvitationService(factory, settings=settings).issue_automatic(rid)
    with factory() as uow:
        job = uow.session.get(Job, uow.session.get(Application, aid).job_id)
        job.status = 'paused'
        uow.commit()
    run_delivery(delivery, int(attempt.notification_id))
    with factory() as uow:
        a = uow.session.get(ExamAttempt, int(attempt.id))
        n = uow.session.get(Notification, int(attempt.notification_id))
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == n.event_key))
        assert (a.invite_status, n.status, n.attempt_count) == ('revoked', 'cancelled', 0)
        assert a.invitation_token_hash is None and event.private_payload_ciphertext is None


class AcceptedWithoutAck:
    """Deliver to Mailpit and then discard the reply, as a network drop might."""
    def send(self, config, message):
        assert SmtpAdapter().send(config, message).status == 'accepted'
        return DeliveryResult('unknown', error_code='SMTP_DELIVERY_UNKNOWN')


def test_timeout_after_accept_unknown(delivery):
    attempt = post_invite(delivery).json()['data']
    run_delivery(delivery, int(attempt['notification_id']), AcceptedWithoutAck())
    with delivery[2]() as uow:
        a = uow.session.get(ExamAttempt, int(attempt['id']))
        n = uow.session.get(Notification, int(attempt['notification_id']))
        assert (a.invite_status, n.status, n.attempt_count) == ('delivery_unknown', 'unknown', 1)


def test_resend_same_attempt_rotates_token(delivery):
    client, identity, factory, *_ = delivery
    attempt = post_invite(delivery).json()['data']
    aid = int(attempt['id'])
    with factory() as uow:
        old = uow.session.get(ExamAttempt, aid).invitation_token_hash
    response = client.post(f'/api/v1/exam-attempts/{aid}/resend', json={'reason': '已核对，重新投递'},
                           headers={**login(identity, 'hr'), 'Idempotency-Key': token_hex(12)})
    assert response.status_code == 202, response.text
    view = response.json()['data']
    assert view['attempt_id'] == str(aid) and view['id'] != attempt['notification_id']
    with factory() as uow:
        assert uow.session.get(ExamAttempt, aid).invitation_token_hash != old
        notice = uow.session.get(Notification, int(attempt['notification_id']))
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == notice.event_key))
        assert notice.status == 'cancelled' and event.private_payload_ciphertext is None


def test_resend_retry_reuses_notice_after_smtp_accepts(delivery):
    client, identity, factory, *_ = delivery
    attempt = post_invite(delivery).json()['data']
    path = f"/api/v1/exam-attempts/{attempt['id']}/resend"
    headers = {**login(identity, 'hr'), 'Idempotency-Key': token_hex(12)}
    reason = {'reason': '核对后重发'}
    first = client.post(path, json=reason, headers=headers).json()['data']
    run_delivery(delivery, int(first['id']))
    with factory() as uow:
        digest = uow.session.get(ExamAttempt, int(attempt['id'])).invitation_token_hash
    replay = client.post(path, json=reason, headers=headers)
    assert replay.status_code == 202
    assert replay.json()['data']['id'] == first['id']
    assert replay.json()['data']['status'] == 'accepted'
    assert client.post(path, json={'reason': '改了原因'}, headers=headers).status_code == 409
    with factory() as uow:
        assert uow.session.get(ExamAttempt, int(attempt['id'])).invitation_token_hash == digest


def test_disabled_revision_outcome_survives_resend(delivery):
    from app.notifications.config_service import halt_pending
    from app.notifications.worker import NotificationDispatch
    client, identity, factory, *_ = delivery
    attempt = post_invite(delivery).json()['data']
    notice_id = int(attempt['notification_id'])
    NotificationDispatch(factory).consume_due()
    with factory() as uow:
        notice = uow.session.get(Notification, notice_id)
        halt_pending(uow.session, notice.mail_config_id)
        uow.commit()
    response = client.post(f"/api/v1/exam-attempts/{attempt['id']}/resend",
                           json={'reason': '已检查并恢复 SMTP'},
                           headers={**login(identity, 'hr'), 'Idempotency-Key': token_hex(12)})
    assert response.status_code == 202, response.text
    run_delivery(delivery, notice_id)
    with factory() as uow:
        notice = uow.session.get(Notification, notice_id)
        assert (notice.status, notice.last_error_code) == ('failed', 'MAIL_CONFIG_DISABLED')


def test_expiring_lease_blocks_smtp_before_sending(delivery, monkeypatch):
    from app.notifications.delivery_service import NotificationDelivery
    _, _, factory, _, _, _, _ = delivery
    attempt = post_invite(delivery).json()['data']
    prepare = NotificationDelivery.prepare

    def finish_after_lease(*args, **kwargs):
        request = prepare(*args, **kwargs)
        after_expiry = Clock().now() + timedelta(seconds=BackgroundJobService.LEASE_SECONDS + 1)
        monkeypatch.setattr(Clock, 'now', lambda _: after_expiry)
        return request

    monkeypatch.setattr(NotificationDelivery, 'prepare', finish_after_lease)
    notice_id = int(attempt['notification_id'])
    run_delivery(delivery, notice_id)
    with factory() as uow:
        notice = uow.session.get(Notification, notice_id)
        assert (notice.status, notice.attempt_count) == ('pending', 0)


def test_pause_then_reopen_does_not_send_previous_invitation(delivery):
    client, identity, factory, app_id, *_ = delivery
    attempt = post_invite(delivery).json()['data']
    with factory() as uow:
        job = uow.session.get(Job, uow.session.get(Application, app_id).job_id)
        job_id, version = job.id, job.row_version
    for action in ('pause', 'open'):
        response = client.post(f'/api/v1/jobs/{job_id}/state', json={'action': action, 'reason': '状态测试'},
                               headers={**login(identity, 'hr'), 'If-Match': f'"{version}"',
                                        'Idempotency-Key': token_hex(12)})
        assert response.status_code == 200, response.text
        version = int(response.headers['ETag'].strip('"'))
    run_delivery(delivery, int(attempt['notification_id']))
    with factory() as uow:
        a = uow.session.get(ExamAttempt, int(attempt['id']))
        assert a.invite_status == 'revoked' and a.invitation_token_hash is None


def test_expired_last_lease_does_not_leave_invitation_sending(delivery):
    from app.notifications.worker import NotificationDispatch, NotificationSendHandler
    _, _, factory, _, _, _, settings = delivery
    attempt = post_invite(delivery).json()['data']
    notice_id = int(attempt['notification_id'])
    NotificationDispatch(factory).consume_due()
    service = BackgroundJobService(factory)
    with factory() as uow:
        job = uow.session.scalar(select(BackgroundJob).where(
            BackgroundJob.job_type == 'notification.send', BackgroundJob.entity_id == notice_id))
        job.attempt_count = service.MAX_ATTEMPTS - 1
        job_id = job.id
        uow.commit()
    lease = service.claim(job_id, 'worker')
    NotificationSendHandler(factory, settings, AcceptedWithoutAck()).prepare(lease)
    with factory() as uow:
        assert uow.session.get(Notification, notice_id).status == 'sending'
        uow.session.get(BackgroundJob, job_id).lease_until = utc_naive(Clock().now() - timedelta(seconds=1))
        uow.commit()
    LeaseRecovery(factory).requeue_expired(Clock().now(), 100)
    with factory() as uow:
        a = uow.session.get(ExamAttempt, int(attempt['id']))
        notice = uow.session.get(Notification, notice_id)
        assert (a.invite_status, notice.status, notice.attempt_count) == ('delivery_unknown', 'unknown', 1)


def test_mailpit_invitation_contents(delivery, caplog):
    _, _, factory, app_id, _, _, _ = delivery
    attempt = post_invite(delivery).json()['data']
    run_delivery(delivery, int(attempt['notification_id']))
    with factory() as uow:
        a = uow.session.get(ExamAttempt, int(attempt['id']))
        n = uow.session.get(Notification, int(attempt['notification_id']))
        title = uow.session.get(Job, uow.session.get(Application, app_id).job_id).title
        assert n.status == 'accepted' and a.invite_status == 'sent'
        digest, message_id = a.invitation_token_hash, n.provider_message_id.strip('<>')
    with httpx.Client(base_url='http://mailpit:8025', trust_env=False, timeout=5) as client:
        messages = client.get('/api/v1/messages', params={'limit': 100}).json()['messages']
        message = next(m for m in messages if m['MessageID'].strip('<>') == message_id)
        body = client.get(f"/api/v1/message/{message['ID']}").json()['Text']
    assert title in body and '30' in body
    token = re.search(r'http://localhost:13000/candidate/exam#token=([\w-]+)', body)[1]
    assert sha256(token.encode()).hexdigest() == digest
    assert token not in caplog.text
