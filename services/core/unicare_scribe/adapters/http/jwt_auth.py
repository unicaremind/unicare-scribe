"""OIDC resource-server authentication: doctor identity from a Zitadel-issued JWT.

The engine verifies the token itself (signature via JWKS, issuer, audience, expiry, lifetime) and
never trusts identity headers added by or passed through the gateway. Only doctor principals come
from JWTs; gateway/service principals stay operator-configured (BearerAuth).

Required claims (names configurable): workspace and doctor UUIDs, set by the identity provider,
plus a scope claim mapped onto engine scopes. Unknown scopes are ignored; no scope, no access.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import threading
import time
from urllib.parse import urlsplit
from uuid import UUID
from ...application.errors import ApplicationError
from ...ports.identity import ActorContext
from .auth import Principal

ALGORITHMS=('RS256','ES256')
DEFAULT_SCOPES={'scribe:read':'draft:read','scribe:write':'draft:write'}


@dataclass(frozen=True)
class JwtConfig:
    issuer: str
    audience: str
    jwks_uri: str = ''
    workspace_claim: str = 'unicare:workspace_id'
    doctor_claim: str = 'unicare:doctor_id'
    scope_claim: str = 'scope'
    scope_map: dict = field(default_factory=lambda:dict(DEFAULT_SCOPES))
    max_lifetime_seconds: int = 3600
    leeway_seconds: int = 30

    def __post_init__(self):
        if not self.issuer or not self.audience:raise ValueError('invalid_jwt_configuration')
        if self.jwks_uri:
            url=urlsplit(self.jwks_uri)
            if url.scheme not in ('https','http') or not url.hostname or url.username or url.password or url.fragment:
                raise ValueError('invalid_jwt_configuration')
        if not 60<=self.max_lifetime_seconds<=86400 or not 0<=self.leeway_seconds<=120:
            raise ValueError('invalid_jwt_configuration')
        if not set(self.scope_map.values())<={'draft:read','draft:write'}:raise ValueError('invalid_jwt_configuration')


import logging

logger=logging.getLogger(__name__)


class JwksCache:
    """Keys by kid. Unknown kids trigger at most one refresh per min_refresh_seconds (no fetch amplification);
    transient fetch failures use a shorter failure_backoff_seconds so recovery is not blocked for a full interval."""
    def __init__(self,fetch,*,ttl_seconds=600,min_refresh_seconds=60,failure_backoff_seconds=5,clock=time.monotonic):
        self.fetch=fetch;self.ttl=ttl_seconds;self.min_refresh=min_refresh_seconds
        self.failure_backoff=failure_backoff_seconds;self.clock=clock
        self.keys={};self.loaded_at=None;self.attempted_at=None;self.failed_at=None;self.lock=threading.Lock()

    def _refresh(self):
        import jwt
        now=self.clock()
        if self.attempted_at is not None and now-self.attempted_at<self.min_refresh:return
        if self.failed_at is not None and now-self.failed_at<self.failure_backoff:return
        try:
            document=self.fetch()
        except Exception as exc:
            self.failed_at=now
            logger.warning('jwks_fetch_failed error=%s',type(exc).__name__)
            return
        keys={}
        for item in document.get('keys',[]) if isinstance(document,dict) else []:
            if not isinstance(item,dict) or not item.get('kid') or item.get('use') not in (None,'sig'):continue
            try:key=jwt.PyJWK(item)
            except Exception:continue
            if key.algorithm_name in ALGORITHMS:keys[item['kid']]=key
        self.keys=keys;self.loaded_at=now;self.attempted_at=now;self.failed_at=None

    def get(self,kid):
        with self.lock:
            stale=self.loaded_at is None or self.clock()-self.loaded_at>self.ttl
            if stale or kid not in self.keys:
                self._refresh()
            return self.keys.get(kid)


def http_fetch(uri,timeout=5):
    def fetch():
        import httpx
        with httpx.Client(timeout=timeout,follow_redirects=False,trust_env=False) as client:
            response=client.get(uri,headers={'Accept':'application/json'})
            if response.status_code!=200 or len(response.content)>262144:raise ValueError('jwks_unavailable')
            return json.loads(response.content)
    return fetch


class JwtAuth:
    def __init__(self,config,*,keys=None,clock=lambda:datetime.now(timezone.utc),provision=None):
        # provision(workspace_id, doctor_id): optional just-in-time membership for doctors this issuer vouches
        # for; called once per doctor per process (it never reactivates a membership disabled in the engine).
        self.config=config;self.clock=clock;self.provision=provision;self.provisioned=set();self.lock=threading.Lock()
        self.keys=keys or JwksCache(http_fetch(config.jwks_uri))

    @property
    def gateway_services(self):return frozenset()

    def authenticate(self,authorization,role):
        import jwt
        if not isinstance(authorization,str) or not authorization.startswith('Bearer '):raise ApplicationError('unauthorized',401)
        token=authorization[7:]
        if len(token)>8192 or token.count('.')!=2:raise ApplicationError('unauthorized',401)
        if role!='doctor':raise ApplicationError('forbidden',403)
        reason='invalid_token'
        try:
            header=jwt.get_unverified_header(token)
            if header.get('alg') not in ALGORITHMS or not isinstance(header.get('kid'),str):
                reason='invalid_header';raise ValueError
            key=self.keys.get(header['kid'])
            if key is None:
                reason='kid_not_found';raise ValueError
            if key.algorithm_name!=header['alg']:
                reason='alg_mismatch';raise ValueError
            now=self.clock().timestamp()
            reason='decode_failed'
            claims=jwt.decode(token,key.key,algorithms=[header['alg']],audience=self.config.audience,issuer=self.config.issuer,
                              leeway=self.config.leeway_seconds,options={'require':['exp','iat','iss','aud'],'verify_iat':False,'verify_exp':False,'verify_nbf':False})
            exp,iat=claims['exp'],claims['iat']
            if not all(type(v) in (int,float) for v in (exp,iat)):
                reason='invalid_timestamps';raise ValueError
            if exp+self.config.leeway_seconds<=now:
                reason='token_expired';raise ValueError
            if iat-self.config.leeway_seconds>now:
                reason='token_issued_in_future';raise ValueError
            if 'nbf' in claims and (type(claims['nbf']) not in (int,float) or claims['nbf']-self.config.leeway_seconds>now):
                reason='token_not_yet_valid';raise ValueError
            if exp-iat>self.config.max_lifetime_seconds:
                reason='lifetime_exceeded';raise ValueError
            workspace,doctor=claims.get(self.config.workspace_claim),claims.get(self.config.doctor_claim)
            if not isinstance(workspace,str) or not isinstance(doctor,str):
                reason='missing_identity_claims';raise ValueError
            reason='invalid_identity_uuid'
            UUID(workspace);UUID(doctor)
            raw=claims.get(self.config.scope_claim,'')
            granted=raw.split() if isinstance(raw,str) else raw if isinstance(raw,list) and all(isinstance(s,str) for s in raw) else None
            if granted is None:
                reason='invalid_scope_claim';raise ValueError
            scopes=frozenset(self.config.scope_map[s] for s in granted if s in self.config.scope_map)
        except ApplicationError:raise
        except Exception as exc:
            logger.warning('jwt_auth_failed reason=%s error=%s',reason,type(exc).__name__)
            raise ApplicationError('unauthorized',401) from None
        if not scopes:raise ApplicationError('forbidden',403)
        if self.provision is not None and (workspace,doctor) not in self.provisioned:
            self.provision(workspace,doctor)
            with self.lock:
                if len(self.provisioned)>100000:self.provisioned.clear()
                self.provisioned.add((workspace,doctor))
        return Principal(ActorContext(workspace,doctor,scopes),datetime.fromtimestamp(exp,timezone.utc))


class CompositeAuth:
    """JWT-shaped bearer tokens go to JwtAuth; opaque pilot tokens go to BearerAuth. No fallthrough."""
    def __init__(self,jwt_auth=None,bearer_auth=None):
        if jwt_auth is None and bearer_auth is None:raise ValueError('invalid_auth_configuration')
        self.jwt=jwt_auth;self.bearer=bearer_auth

    @property
    def gateway_services(self):
        return self.bearer.gateway_services if self.bearer else frozenset()

    def authenticate(self,authorization,role):
        token=authorization[7:] if isinstance(authorization,str) and authorization.startswith('Bearer ') else ''
        handler=self.jwt if token.count('.')==2 else self.bearer
        if handler is None:raise ApplicationError('unauthorized',401)
        return handler.authenticate(authorization,role)

    def revoke(self,token_sha256):
        if self.bearer:self.bearer.revoke(token_sha256)
