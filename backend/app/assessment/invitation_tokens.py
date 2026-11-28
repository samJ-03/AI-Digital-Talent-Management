"""Invitation secrets live only as a hash and a short-lived encrypted payload."""
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from secrets import token_urlsafe

from app.assessment.models.exams import ExamAttempt
from app.core.errors import DomainError


@dataclass(frozen=True, slots=True)
class EncryptedTokenPayload:
    """Internal handoff to notification delivery; never a public DTO."""

    token_hash: str
    ciphertext: str = field(repr=False)
    expires_at: datetime


class InvitationTokenService:
    """Issue a new token on a freshly created attempt inside the caller's UoW."""

    def __init__(self, cipher):
        self.cipher = cipher

    def issue(self, uow, attempt_id: int) -> EncryptedTokenPayload:
        """Store a digest on the attempt and return only encrypted delivery data."""
        attempt = uow.session.get(ExamAttempt, attempt_id)
        if attempt is None or attempt.invitation_token_hash or self.cipher is None:
            raise DomainError('INVITATION_TOKEN_UNAVAILABLE', 409, '无法建立考次入口')
        return self._replace(attempt)

    def rotate(self, uow, attempt_id: int) -> EncryptedTokenPayload:
        """Invalidate the previous secret while preserving the attempt and its expiry."""
        attempt = uow.session.get(ExamAttempt, attempt_id)
        if attempt is None or not attempt.invitation_token_hash or self.cipher is None:
            raise DomainError('INVITATION_TOKEN_UNAVAILABLE', 409, '无法轮换考次入口')
        return self._replace(attempt)

    def _replace(self, attempt):
        token = token_urlsafe(32)
        digest = sha256(token.encode()).hexdigest()
        payload = EncryptedTokenPayload(digest, self.cipher.encrypt(token), attempt.valid_until)
        attempt.invitation_token_hash = digest
        return payload
