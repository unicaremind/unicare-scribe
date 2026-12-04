"""Durable whole-file ASR claims. No network work in these transactions."""
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import select, update, func, or_, and_, String, DateTime
from ...contracts import parse
from ...ports.identity import ActorContext, GatewayContext
from .postgres import require, digest


ERROR_CODES=frozenset({'asr_timeout','asr_network_error','asr_unavailable','asr_request_rejected',
    'asr_response_too_large','invalid_asr_response','asr_output_incomplete','empty_transcript',
    'unsupported_audio_format','audio_too_large','asr_internal_error'})


class PostgresASRTasks:
    def __init__(self,repository,*,lease_seconds=180,memory=None):
        require(type(lease_seconds) is int and 1<=lease_seconds<=600,'invalid_asr_lease',422)
        self.repo=repository;self.t=repository.t;self.lease_seconds=lease_seconds
        require(memory is None or (memory.engine is repository.engine and memory.schema==repository.t['drafts'].schema+'_memory'),'memory_database_mismatch',422)
        self.memory=memory
        self.manages_context=True

    def _context_cleanup_query(self):
        require(self.memory is not None,'memory_not_configured')
        t,d,p=self.t['asr_tasks'],self.t['drafts'],self.memory.prefs
        auth=t.c.context_authorization
        expires=auth['expires_at'].astext.cast(DateTime(timezone=True))
        unverified=or_(auth.is_(None),auth['origin'].astext.is_distinct_from('doctor_memory'))
        revoked=or_(p.c.enabled.is_(False),auth['epoch'].astext.is_distinct_from(func.coalesce(p.c.context_epoch,0).cast(String)))
        expired=expires<=func.statement_timestamp()
        source=t.join(d,d.c.id==t.c.draft_id).outerjoin(p,and_(p.c.workspace_id==d.c.workspace_id,p.c.doctor_id==d.c.doctor_id))
        return source,unverified,revoked,expired,expires

    def context_cleanup_status(self):
        """Trusted maintenance aggregate only: no identifiers, context, or mutations."""
        source,unverified,revoked,expired,expires=self._context_cleanup_query()
        with self.repo.engine.connect() as c:
            row=c.execute(select(
                func.count().filter(or_(unverified,revoked,expired)).label('pending_contexts'),
                func.count().filter(unverified).label('unverified_contexts'),
                func.count().filter(revoked).label('revoked_contexts'),
                func.count().filter(expired).label('expired_contexts'),
                func.max(func.extract('epoch',func.statement_timestamp()-expires)).filter(expired).label('oldest_expired_seconds'))
                .select_from(source).where(self.t['asr_tasks'].c.context.is_not(None))).mappings().one()
        return {key:(None if value is None else int(value)) for key,value in row.items()}

    def purge_revoked_contexts(self,*,batch_size=100):
        """Bounded maintenance; preserve authorization denial after plaintext is removed."""
        require(type(batch_size) is int and 1<=batch_size<=1000,'invalid_batch_size',422)
        require(self.memory is not None,'memory_not_configured')
        t,d,m=self.t['asr_tasks'],self.t['drafts'],self.t['memberships']
        source,unverified,revoked,expired,_=self._context_cleanup_query()
        with self.repo.engine.begin() as c:
            # Filter revoked rows before the limit: valid contexts must not starve cleanup.
            candidates=c.execute(select(t.c.recording_id,t.c.draft_id,d.c.workspace_id,d.c.doctor_id)
                .select_from(source).where(t.c.context.is_not(None),or_(unverified,revoked,expired))
                .order_by(t.c.recording_id).limit(batch_size)).mappings().all()
            cleared=0
            for row in candidates:
                member=c.execute(select(m.c.doctor_id).where(m.c.workspace_id==row['workspace_id'],
                    m.c.doctor_id==row['doctor_id']).with_for_update(read=True,skip_locked=True)).first()
                if member is None:continue
                draft=c.execute(select(d.c.id).where(d.c.id==row['draft_id']).with_for_update(skip_locked=True)).first()
                if draft is None:continue
                task=c.execute(select(t).where(t.c.recording_id==row['recording_id']).with_for_update()).mappings().one()
                if task['context'] is None:continue
                actor=ActorContext(row['workspace_id'],row['doctor_id'],frozenset())
                authorization=task['context_authorization']
                if authorization and authorization.get('origin')=='doctor_memory' and self.memory.authorize_context(c,actor,authorization):continue
                c.execute(update(t).where(t.c.recording_id==row['recording_id']).values(
                    context=None,context_authorization={'origin':'revoked'}))
                cleared+=1
            return cleared

    def claim(self,provider_hash,*,max_attempts=3):
        require(isinstance(provider_hash,str) and 0<len(provider_hash)<=64,'invalid_asr_provider',422)
        require(type(max_attempts) is int and 1<=max_attempts<=10,'invalid_asr_budget',422)
        d,r,a,t,m=self.t['drafts'],self.t['recordings'],self.t['capture_audio'],self.t['asr_tasks'],self.t['memberships']
        with self.repo.engine.begin() as c:
            candidates=c.execute(select(t.c.recording_id,t.c.draft_id,d.c.workspace_id,d.c.doctor_id)
                .join(d,d.c.id==t.c.draft_id).where(d.c.deleted.is_(False),d.c.active_input.is_(False),or_(
                    and_(t.c.state=='queued',t.c.available_at<=func.clock_timestamp()),
                    and_(t.c.state.in_(('running','result_ready')),or_(t.c.lease_until.is_(None),t.c.lease_until<=func.clock_timestamp()))))
                .order_by(t.c.available_at,t.c.recording_id).limit(20)).mappings().all()
            for candidate in candidates:
                # Match public write lock order: membership, draft, task. Never wait holding a later lock.
                member=c.execute(select(m.c.active).where(m.c.workspace_id==candidate['workspace_id'],
                    m.c.doctor_id==candidate['doctor_id']).with_for_update(read=True,skip_locked=True)).first()
                if member is None:continue
                draft=c.execute(select(d).where(d.c.id==candidate['draft_id']).with_for_update(skip_locked=True)).mappings().first()
                if draft is None:continue
                task=c.execute(select(t).where(t.c.recording_id==candidate['recording_id']).with_for_update()).mappings().one()
                now=c.execute(select(func.clock_timestamp())).scalar_one()
                if task['state'] not in ('queued','running','result_ready'):continue
                if task['lease_until'] is not None and task['lease_until']>now:continue
                if task['state']=='queued' and task['available_at']>now:continue
                recording=c.execute(select(r).where(r.c.id==task['recording_id'])).mappings().one()
                if not member.active or draft['deleted'] or draft['expires_at']<=now or recording['expires_at']<=now:
                    self._close(c,task,'cancelled' if not member.active else 'expired');continue
                if draft['active_input']:continue
                if task['state']=='running' and task['dispatched']:
                    self._close(c,task,'unknown','asr_outcome_unknown');continue
                if task['state']!='result_ready' and task['provider_hash'] not in (None,provider_hash):
                    self._close(c,task,'failed','asr_configuration_changed');continue
                if task['state']!='result_ready' and task['attempts']>=(task['max_attempts'] or max_attempts):
                    self._close(c,task,'failed','asr_budget_exhausted');continue
                audio=None
                if task['state']!='result_ready':
                    audio=c.execute(select(a.c.content).where(a.c.recording_id==recording['id'],a.c.expires_at>now)).scalar()
                    if audio is None:
                        self._close(c,task,'expired','audio_unavailable');continue
                if task['lease_token'] and task['state']=='running':
                    c.execute(update(self.t['asr_attempts']).where(self.t['asr_attempts'].c.id==task['lease_token']).values(outcome='not_dispatched'))
                token=str(uuid4());ready=task['state']=='result_ready'
                c.execute(update(t).where(t.c.recording_id==recording['id']).values(
                    state='result_ready' if ready else 'running',lease_token=token,
                    lease_until=min(now+timedelta(seconds=self.lease_seconds),recording['expires_at'],draft['expires_at']),
                    provider_hash=task['provider_hash'] or provider_hash,max_attempts=task['max_attempts'] or max_attempts,dispatched=False,error_code=None))
                if not ready:c.execute(self.t['asr_attempts'].insert().values(id=token,recording_id=recording['id'],outcome='not_dispatched'))
                return dict(recording,recording_id=recording['id'],workspace_id=draft['workspace_id'],
                    doctor_id=draft['doctor_id'],lease_token=token,state='result_ready' if ready else 'running',
                    result=task['result'],context=task['context'],context_frozen=task['context_frozen'],
                    content=bytes(audio) if audio is not None else None)
        return None

    def _close(self,c,task,state,code=None):
        t=self.t['asr_tasks']
        c.execute(update(t).where(t.c.recording_id==task['recording_id']).values(state=state,error_code=code,
            lease_token=None,lease_until=None,result=None,context=task['context'] if state=='unknown' else None))
        if task['lease_token']:
            a=self.t['asr_attempts'];c.execute(update(a).where(a.c.id==task['lease_token']).values(outcome=state))

    @contextmanager
    def _locked(self,claim):
        actor=ActorContext(claim['workspace_id'],claim['doctor_id'],frozenset({'draft:write'}))
        with self.repo.transaction(actor,claim['draft_id']) as tx:
            t,r=self.t['asr_tasks'],self.t['recordings']
            task=tx.c.execute(select(t).where(t.c.recording_id==claim['recording_id'],t.c.draft_id==claim['draft_id']).with_for_update()).mappings().first()
            recording=tx.c.execute(select(r).where(r.c.id==claim['recording_id'])).mappings().first()
            tx.ensure_valid()
            require(task is not None and task['lease_token']==claim['lease_token'] and task['lease_until']>tx.now,'asr_lease_lost')
            require(recording is not None and recording['expires_at']>tx.now,'recording_expired',410)
            require(not tx.row['active_input'],'input_active')
            yield tx,task,recording

    def dispatch(self,claim,context):
        require(context is None or isinstance(context,str) and len(context)<=600,'invalid_asr_context',422)
        blocked=False
        with self._locked(claim) as (tx,task,recording):
            require(task['state']=='running' and not task['dispatched'],'asr_already_dispatched')
            effective=task['context'] if task['context_frozen'] else context
            authorization=task['context_authorization']
            if task['context_frozen'] and (effective or authorization is not None):
                if (not authorization or authorization.get('origin')!='doctor_memory' or self.memory is None or
                      not self.memory.authorize_context(tx.c,tx.actor,authorization)):blocked=True
            elif not task['context_frozen']:
                if self.memory is not None:
                    effective,authorization=self.memory.context_snapshot(tx.c,tx.actor)
                else:effective=None;authorization=None
            # Waiting for the memory lock may cross either lease or recording deadline.
            tx.ensure_valid()
            require(task['lease_until']>tx.now,'asr_lease_lost')
            require(recording['expires_at']>tx.now,'recording_expired',410)
            if blocked:
                self._close(tx.c,task,'failed','asr_context_revoked')
                tx.c.execute(update(self.t['asr_attempts']).where(self.t['asr_attempts'].c.id==claim['lease_token']).values(outcome='not_dispatched'))
            else:
                tx.c.execute(update(self.t['asr_tasks']).where(self.t['asr_tasks'].c.recording_id==claim['recording_id']).values(
                    dispatched=True,attempts=task['attempts']+1,context=effective,context_frozen=True,context_authorization=authorization))
                tx.c.execute(update(self.t['asr_attempts']).where(self.t['asr_attempts'].c.id==claim['lease_token']).values(outcome='may_have_sent'))
        # Raise only after the blocked state commits; retries must not spin or consume budget.
        require(not blocked,'asr_context_revoked')
        return effective

    def save_result(self,claim,payload):
        payload=parse('handoff','Final',payload)
        with self._locked(claim) as (tx,task,recording):
            if task['state']=='result_ready':
                require(task['result']==payload,'asr_result_mismatch')
                return
            require(task['state']=='running' and task['dispatched'],'asr_not_dispatched')
            require(payload['draft_id']==claim['draft_id'] and payload['recording_id']==claim['recording_id']
                and all(payload[k]==recording[k] for k in ('source_id','base_revision','audio_sha256','audio_bytes','last_chunk_seq'))
                and payload['transcript_revision']==1 and digest(payload['segments'])==payload['transcript_digest'],'asr_result_mismatch')
            tx.c.execute(update(self.t['asr_tasks']).where(self.t['asr_tasks'].c.recording_id==claim['recording_id']).values(state='result_ready',result=payload))
            tx.c.execute(update(self.t['asr_attempts']).where(self.t['asr_attempts'].c.id==claim['lease_token']).values(outcome='completed'))

    def handoff(self,claim,service_id):
        with self._locked(claim) as (tx,task,_):
            require(task['state']=='result_ready' and task['result'] is not None,'asr_result_not_ready')
            return self.repo._accept_final(tx.c,GatewayContext(service_id,claim['workspace_id']),task['result'],asr_lease=claim['lease_token'])

    def release_result(self,claim):
        # A failed DB handoff never turns a successful recognition into a new provider request.
        with self._locked(claim) as (tx,task,_):
            require(task['state']=='result_ready','asr_result_not_ready')
            tx.c.execute(update(self.t['asr_tasks']).where(self.t['asr_tasks'].c.recording_id==claim['recording_id']).values(lease_token=None,lease_until=None))

    def fail(self,claim,error,*,max_attempts):
        with self._locked(claim) as (tx,task,_):
            require(task['state']=='running','asr_not_running')
            code=error.code if error.code in ERROR_CODES else 'asr_internal_error'
            safe=error.outcome in ('not_dispatched','rejected')
            state='queued' if safe and error.retryable and task['attempts']<task['max_attempts'] else 'failed' if safe or error.outcome=='completed' else 'unknown'
            self._close(tx.c,task,state,code)
            if state=='queued':
                # Keep the frozen context across safe retries; its contents still inherit draft TTL.
                tx.c.execute(update(self.t['asr_tasks']).where(self.t['asr_tasks'].c.recording_id==claim['recording_id']).values(
                    context=task['context'],available_at=tx.now+timedelta(seconds=2**task['attempts'])))
            return state
