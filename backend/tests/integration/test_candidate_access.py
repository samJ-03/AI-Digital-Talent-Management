"""T24 candidate boundary, with real Redis, MySQL and Mailpit."""
from datetime import timedelta
import re

import httpx
import pytest
from sqlalchemy import select

from app.assessment.models.exams import ExamAttempt
from app.assessment.code_store import CodeStore
from app.core.clock import Clock
from app.core.secrets import SecretCipher
from app.core.uow import SqlAlchemyUow
from app.notifications.models import Notification
from app.runtime.job_service import utc_naive
from app.runtime.models import OutboxEvent
from tests.integration.test_invitation_delivery import (
    candidates, delivery, evaluations, generation, identity, imports, invitation, matching, merges,
    post_invite, profiles, run_delivery,
)
from tests.integration.test_identity import login

API = '/api/v1/candidate/access'


@pytest.fixture
def entry(delivery):
    """Freeze an actual T22 attempt, using the synthetic T23 SMTP acceptance state."""
    result = post_invite(delivery).json()['data']
    delivery[0].cookies.clear()
    attempt_id = int(result['id'])
    with delivery[2]() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        notice = uow.session.get(Notification, int(result['notification_id']))
        event = uow.session.scalar(select(OutboxEvent).where(OutboxEvent.event_key == notice.event_key))
        cipher = SecretCipher(delivery[-1].encryption_key.get_secret_value())
        token = cipher.decrypt(event.private_payload_ciphertext)
        attempt.invite_status, notice.status, event.state = 'sent', 'accepted', 'sent'
        event.private_payload_ciphertext = None
        uow.commit()
    return delivery, token, attempt_id


def exchange(entry):
    """Use only the email link token as a candidate credential."""
    return entry[0][0].post(API + '/exchange', json={'invitation_token': entry[1]})


def mail_code(entry):
    """Run the persisted verification delivery and read only this synthetic message."""
    fixture, _, attempt_id = entry
    with fixture[2]() as uow:
        n = uow.session.scalars(select(Notification).where(
            Notification.attempt_id == attempt_id, Notification.purpose == 'verify_code',
        ).order_by(Notification.id.desc())).first()
        assert n is not None
        notice_id = n.id
    run_delivery(fixture, notice_id)
    with fixture[2]() as uow:
        notice = uow.session.get(Notification, notice_id)
        assert notice.status == 'accepted'
        attempt = uow.session.get(ExamAttempt, attempt_id)
        assert attempt.invite_status == 'sent'
        assert notice.recipient_snapshot == attempt.email_snapshot
        message_id = notice.provider_message_id.strip('<>')
    with httpx.Client(base_url='http://mailpit:8025', trust_env=False, timeout=5) as mailpit:
        messages = mailpit.get('/api/v1/messages', params={'limit': 100}).json()['messages']
        message = next(m for m in messages if m['MessageID'].strip('<>') == message_id)
        body = mailpit.get(f"/api/v1/message/{message['ID']}").json()['Text']
    return re.search(r'(?<!\d)\d{6}(?!\d)', body)[0]


def test_unverified_no_questions(entry):
    client = entry[0][0]
    assert client.post(API + '/send-code').status_code == 401
    response = exchange(entry)
    assert response.status_code == 200
    assert set(response.json()['data']) == {'id', 'masked_email', 'expires_at'}
    assert 'HttpOnly' in response.headers['set-cookie']
    assert 'samesite=strict' in response.headers['set-cookie'].lower()
    assert 'talent_exam=' not in response.headers['set-cookie']
    assert client.post(API + '/send-code', json={'email': 'other@example.test'}).status_code == 422


def test_code_single_use_and_rate_limit(entry, caplog):
    client = entry[0][0]
    assert exchange(entry).status_code == 200
    first = client.post(API + '/send-code')
    assert first.status_code == 202
    repeated = client.post(API + '/send-code')
    assert repeated.status_code == 429 and repeated.headers.get('retry-after')
    code = mail_code(entry)
    context_cookie = client.cookies.get('talent_verify')
    assert exchange(entry).status_code == 200
    assert client.cookies.get('talent_verify') == context_cookie
    verified = client.post(API + '/verify', json={'code': code})
    assert verified.status_code == 200
    assert verified.json()['data'] == {'attempt_id': str(entry[2]), 'state': 'not_started'}
    assert 'HttpOnly' in verified.headers['set-cookie']
    replay = client.post(API + '/verify', json={'code': code}, headers={'Cookie': f'talent_verify={context_cookie}'})
    assert replay.status_code == 401
    assert code not in caplog.text


def test_session_bound_to_attempt(entry):
    from app.assessment.candidate_sessions import CandidateSessionStore
    fixture, _, attempt_id = entry
    client = fixture[0]
    assert exchange(entry).status_code == 200
    assert client.post(API + '/send-code').status_code == 202
    assert client.post(API + '/verify', json={'code': mail_code(entry)}).status_code == 200
    runtime = client.app.state.identity
    store = CandidateSessionStore(runtime.redis, runtime.settings.session_namespace, runtime.uow_factory)
    cookie = client.cookies.get('talent_exam')
    assert store.require(cookie).attempt_id == attempt_id
    assert client.get('/api/v1/auth/me').status_code == 401
    with fixture[2]() as uow:
        uow.session.get(ExamAttempt, attempt_id).invitation_token_hash = '0' * 64
        uow.commit()
    from app.core.errors import DomainError
    with pytest.raises(DomainError):
        store.require(cookie)


def test_invalid_token_no_email_leak(entry):
    client = entry[0][0]
    response = client.post(API + '/exchange', json={'invitation_token': 'A' * 43})
    assert response.status_code == 401 and 'masked_email' not in response.text


def test_revoked_link_fails(entry):
    fixture, _, attempt_id = entry
    client = fixture[0]
    assert exchange(entry).status_code == 200
    with fixture[2]() as uow:
        attempt = uow.session.get(ExamAttempt, attempt_id)
        version = attempt.row_version
    response = client.post(f'/api/v1/exam-attempts/{attempt_id}/revoke', json={'reason': '撤销测试'},
                           headers={**login(fixture[1], 'hr'), 'If-Match': f'"{version}"'})
    assert response.status_code == 200
    assert client.post(API + '/send-code').status_code == 401
    assert exchange(entry).status_code == 401


def test_started_exam_reverify_before_deadline(entry):
    fixture, _, attempt_id = entry
    now = utc_naive(Clock().now())
    with fixture[2]() as uow:
        a = uow.session.get(ExamAttempt, attempt_id)
        a.state, a.started_at = 'in_progress', now - timedelta(minutes=3)
        a.valid_until, a.deadline_at = now - timedelta(minutes=2), now + timedelta(minutes=15)
        uow.commit()
    assert exchange(entry).status_code == 200
    client = fixture[0]
    assert client.post(API + '/send-code').status_code == 202
    assert client.post(API + '/verify', json={'code': mail_code(entry)}).json()['data']['state'] == 'in_progress'


def test_wrong_code_limit_is_shared_across_exchanges(entry):
    client = entry[0][0]
    assert exchange(entry).status_code == 200
    assert client.post(API + '/send-code').status_code == 202
    code = mail_code(entry)
    wrong = '000000' if code != '000000' else '000001'
    for _ in range(3):
        assert client.post(API + '/verify', json={'code': wrong}).status_code == 401
    original = client.cookies.get('talent_verify')
    client.cookies.clear()
    assert exchange(entry).status_code == 200
    assert client.cookies.get('talent_verify') != original
    assert client.post(API + '/send-code').status_code == 429
    assert client.post(API + '/verify', json={'code': wrong}).status_code == 401
    assert client.post(API + '/verify', json={'code': wrong}).status_code == 429
    assert client.post(API + '/verify', json={'code': code},
                       headers={'Cookie': f'talent_verify={original}'}).status_code == 429


def test_expired_code_cannot_verify(entry):
    client = entry[0][0]
    assert exchange(entry).status_code == 200
    assert client.post(API + '/send-code').status_code == 202
    code = mail_code(entry)
    runtime = client.app.state.identity
    codes = CodeStore(runtime.redis, runtime.settings.session_namespace)
    runtime.redis.expire(codes.key('code', entry[2]), 0)
    assert client.post(API + '/verify', json={'code': code}).status_code == 401


def test_queued_code_is_cancelled_after_rotation(entry):
    fixture, _, attempt_id = entry
    client = fixture[0]
    assert exchange(entry).status_code == 200
    assert client.post(API + '/send-code').status_code == 202
    changed_digest = '0' * 64
    with fixture[2]() as uow:
        notice_id = uow.session.scalar(select(Notification.id).where(
            Notification.attempt_id == attempt_id, Notification.purpose == 'verify_code'))
        uow.session.get(ExamAttempt, attempt_id).invitation_token_hash = changed_digest
        uow.commit()
    assert exchange(entry).status_code == 401
    assert client.post(API + '/send-code').status_code == 401
    run_delivery(fixture, notice_id)
    with fixture[2]() as uow:
        notice = uow.session.get(Notification, notice_id)
        assert (notice.status, notice.attempt_count) == ('cancelled', 0)
        attempt = uow.session.get(ExamAttempt, attempt_id)
        assert (attempt.invite_status, attempt.invitation_token_hash) == ('sent', changed_digest)


def test_rolled_back_send_does_not_consume_quota(entry, monkeypatch):
    client = entry[0][0]
    assert exchange(entry).status_code == 200

    def reject_commit(uow):
        uow.session.flush()
        raise RuntimeError('synthetic rollback before commit')

    with monkeypatch.context() as patch:
        patch.setattr(SqlAlchemyUow, 'commit', reject_commit)
        with pytest.raises(RuntimeError, match='synthetic rollback'):
            client.post(API + '/send-code')
    with entry[0][2]() as uow:
        assert uow.session.scalar(select(Notification.id).where(
            Notification.attempt_id == entry[2], Notification.purpose == 'verify_code')) is None
    assert client.post(API + '/send-code').status_code == 202
    runtime = client.app.state.identity
    codes = CodeStore(runtime.redis, runtime.settings.session_namespace)
    assert not runtime.redis.exists(codes.key('code', entry[2]))
    assert client.post(API + '/verify', json={'code': mail_code(entry)}).status_code == 200
