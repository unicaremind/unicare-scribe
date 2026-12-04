"""Operator-issued opaque bearer credentials for a controlled pilot.

Only SHA-256 digests are configured server-side. No identity is accepted from
request JSON or identity headers. This is not an OIDC/login implementation.
"""
from dataclasses import dataclass
from datetime import datetime,timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from ...application.errors import ApplicationError
from ...ports.identity import ActorContext,GatewayContext


@dataclass(frozen=True)
class Principal:
    context: ActorContext | GatewayContext
    expires_at: datetime


class BearerAuth:
    def __init__(self,records,*,clock=lambda:datetime.now(timezone.utc)):
        self.clock=clock;self.records={}
        if not isinstance(records,list) or not 1<=len(records)<=10000:raise ValueError('invalid_auth_configuration')
        for record in records:
            common={'token_sha256','role','workspace_id','expires_at'}
            if record.get('role')=='doctor':
                if set(record)!=common|{'doctor_id','scopes'}:raise ValueError('invalid_auth_configuration')
                if not isinstance(record['scopes'],list) or not set(record['scopes'])<={'draft:read','draft:write'}:
                    raise ValueError('invalid_auth_configuration')
                context=ActorContext(record['workspace_id'],record['doctor_id'],frozenset(record['scopes']))
            elif record.get('role')=='gateway':
                if set(record)!=common|{'service_id'} or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',record['service_id']):
                    raise ValueError('invalid_auth_configuration')
                context=GatewayContext(record['service_id'],record['workspace_id'])
            else:raise ValueError('invalid_auth_configuration')
            digest=record['token_sha256']
            expires=datetime.fromisoformat(record['expires_at'].replace('Z','+00:00'))
            if expires.tzinfo is None or not re.fullmatch(r'[0-9a-f]{64}',digest) or digest in self.records:
                raise ValueError('invalid_auth_configuration')
            self.records[digest]=Principal(context,expires)

    @classmethod
    def from_file(cls,path):
        with Path(path).open('rb') as stream:payload=stream.read(1048577)
        if len(payload)>1048576:raise ValueError('auth_file_too_large')
        return cls(json.loads(payload))

    @property
    def gateway_services(self):
        return frozenset(p.context.service_id for p in self.records.values() if isinstance(p.context,GatewayContext))

    def authenticate(self,authorization,role):
        if not isinstance(authorization,str) or not authorization.startswith('Bearer '):
            raise ApplicationError('unauthorized',401)
        token=authorization[7:]
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,256}',token):raise ApplicationError('unauthorized',401)
        principal=self.records.get(sha256(token.encode()).hexdigest())
        if principal is None or principal.expires_at<=self.clock():raise ApplicationError('unauthorized',401)
        expected=ActorContext if role=='doctor' else GatewayContext
        if not isinstance(principal.context,expected):raise ApplicationError('forbidden',403)
        return principal

    def revoke(self,token_sha256):
        self.records.pop(token_sha256,None)
