"""Short-lived Redis verification state; no plaintext code or cookie is persisted."""
from hashlib import sha256
from hmac import digest
import json
from secrets import token_urlsafe

from redis.exceptions import RedisError

from app.assessment.candidate_sessions import unavailable
from app.core.errors import DomainError

_INCREMENT = """
local n=redis.call('INCR', KEYS[1])
if n==1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return n
"""
_ACTIVATE = """
local remaining=redis.call('TTL',KEYS[1])
if remaining<1 or redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
local ttl=math.min(remaining,tonumber(ARGV[3]))
if ttl<1 then return 0 end
redis.call('SET',KEYS[2],ARGV[2],'EX',ttl)
return 1
"""
_EXISTING_CONTEXT = """
if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
return redis.call('TTL',KEYS[1])
"""
_PROMOTE = """
if redis.call('EXISTS',KEYS[1])==0 then return 0 end
if not redis.call('GET',KEYS[2]) then return 0 end
if tonumber(redis.call('GET',KEYS[3]) or '0')>=5 then return -1 end
if redis.call('GET',KEYS[2])~=ARGV[1] then
    local n=redis.call('INCR',KEYS[3])
    if n==1 then redis.call('EXPIRE',KEYS[3],600) end
    if n>=5 then return -1 end
    return 0
end
redis.call('SET',KEYS[4],ARGV[2],'EX',ARGV[3])
redis.call('DEL',KEYS[1],KEYS[2])
return 1
"""


def rate_limited(seconds):
    """Return a fixed, non-sensitive retry interval."""
    return DomainError('RATE_LIMITED', 429, '请求过于频繁，请稍后再试', {'retry_after': seconds})


class CodeStore:
    """Use atomic Redis operations for TTL, resend limits and single-use verification."""

    CONTEXT_TTL = 600
    CODE_TTL = 300
    RESEND_INTERVAL = 60

    def __init__(self, redis, namespace):
        self.redis = redis
        self.prefix = namespace + ':candidate:'

    def key(self, scope, credential):
        """Hash opaque identifiers before using them as Redis keys."""
        return self.prefix + scope + ':' + sha256(str(credential).encode()).hexdigest()

    def _call(self, name, *args, **kwargs):
        try:
            return getattr(self.redis, name)(*args, **kwargs)
        except RedisError:
            raise DomainError('SESSION_STORE_UNAVAILABLE', 503, '核验服务暂不可用') from None

    def limit_exchange(self, attempt_id):
        """Bound verification contexts per invitation independently of the gateway's IP limit."""
        if self._call('eval', _INCREMENT, 1, self.key('exchange-rate', attempt_id), 60) > 30:
            raise rate_limited(60)

    def context(self, attempt_id, invitation_digest, ttl):
        """Create an opaque verification cookie tied to the current token digest."""
        value = token_urlsafe(32)
        self._call('setex', self.key('verify', value), ttl, json.dumps([attempt_id, invitation_digest]))
        return value

    def existing_context_ttl(self, credential, attempt_id, invitation_digest):
        """Reuse the browser context without extending or rebinding its active code."""
        if len(credential) != 43:
            return 0
        return max(0, self._call('eval', _EXISTING_CONTEXT, 1, self.key('verify', credential),
                                 json.dumps([attempt_id, invitation_digest])))

    def bindings(self, scope, credential):
        """Load a server-held attempt/digest pair or fail without revealing the email."""
        if len(credential) != 43:
            raise unavailable()
        raw = self._call('get', self.key(scope, credential))
        if not raw:
            raise unavailable()
        return tuple(json.loads(raw))

    def prepare_challenge(self, context, code):
        """Return the hashed context key and code proof for the encrypted delivery payload."""
        return self.key('verify', context), self._digest(context, code)

    def activate_challenge(self, attempt_id, invitation_digest, context_key, code_proof, ttl):
        """Publish a code only after its notification has committed, before sending SMTP."""
        return bool(self._call('eval', _ACTIVATE, 2, context_key, self.key('code', attempt_id),
                               json.dumps([attempt_id, invitation_digest]), code_proof, ttl))

    @staticmethod
    def _digest(context, code):
        return digest(context.encode(), code.encode(), 'sha256').hex()

    def promote(self, attempt_id, invitation_digest, context, code, ttl):
        """Verify once; the resulting session exists only if this code won the atomic transition."""
        value = token_urlsafe(32)
        output = self._call('eval', _PROMOTE, 4, self.key('verify', context), self.key('code', attempt_id),
                            self.key('errors', attempt_id), self.key('exam', value),
                            self._digest(context, code), json.dumps([attempt_id, invitation_digest]), ttl)
        if output < 0:
            raise rate_limited(600)
        if output != 1:
            raise unavailable()
        return value
