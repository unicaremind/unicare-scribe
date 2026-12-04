"""Transactional PostgreSQL repository. SQL/credentials never reach public errors."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from uuid import UUID, uuid4
from sqlalchemy import select, update, delete, and_, or_, func
from .schema import tables
from ...application.errors import ApplicationError
from ...ports.identity import ActorContext, GatewayContext
from ...contracts import parse


PREVIEW_CHARS=20


def list_preview(snapshot):
    """First chief-complaint text fact of a snapshot, cut to PREVIEW_CHARS code points; None if absent."""
    if not isinstance(snapshot,dict):return None
    for fact in snapshot.get('facts') or []:
        value=fact.get('value') if isinstance(fact,dict) else None
        if fact.get('field_key')=='chief_complaint' and isinstance(value,dict) and value.get('kind')=='text' and isinstance(value.get('text'),str):
            text=' '.join(value['text'].split())
            return text[:PREVIEW_CHARS]+('…' if len(text)>PREVIEW_CHARS else '') if text else None
    return None


def digest(value):
    return sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def utc(value):
    return datetime.fromisoformat(value.replace('Z','+00:00')) if isinstance(value,str) else value


def iso(value):
    return value.astimezone(timezone.utc).isoformat().replace('+00:00','Z')


def require(condition, code, status=409):
    if not condition:raise ApplicationError(code,status)


class PostgresRepository:
    def __init__(self,engine,schema,*,gateway_services=frozenset()):
        require(engine.dialect.name=='postgresql','postgresql_required',500)
        self.engine=engine
        _,self.t=tables(schema)
        self.gateway_services=frozenset(gateway_services)

    def provision_member(self,workspace_id,doctor_id):
        """First sight of a doctor vouched for by the trusted identity service: create an active membership.

        Never reactivates or modifies an existing row, so a membership deactivated here stays blocked
        whatever the identity service says. Returns True when a row was created.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        t=self.t['memberships']
        with self.engine.begin() as c:
            done=c.execute(pg_insert(t).values(workspace_id=workspace_id,doctor_id=doctor_id,active=True)
                           .on_conflict_do_nothing(index_elements=['workspace_id','doctor_id'])).rowcount
        return done==1

    def _member(self,c,actor,scope,exclusive=False):
        require(isinstance(actor,ActorContext) and scope in actor.scopes,'forbidden',403)
        t=self.t['memberships']
        row=c.execute(select(t.c.active).where(t.c.workspace_id==actor.workspace_id,t.c.doctor_id==actor.doctor_id).with_for_update(read=not exclusive)).first()
        require(row is not None and row.active,'forbidden',403)

    def _draft(self,c,actor,draft_id,scope='draft:write',allow_expired=False):
        self._member(c,actor,scope)
        t=self.t['drafts']
        row=c.execute(select(t).where(t.c.id==draft_id,t.c.workspace_id==actor.workspace_id,t.c.doctor_id==actor.doctor_id).with_for_update(read=scope=='draft:read')).mappings().first()
        require(row is not None,'not_found',404)
        now=c.execute(select(func.clock_timestamp())).scalar_one()
        require(not row['deleted'] and (allow_expired or row['expires_at']>now),'draft_expired',410)
        return dict(row),now

    @contextmanager
    def transaction(self,actor,draft_id,scope='draft:write'):
        with self.engine.begin() as c:
            row,now=self._draft(c,actor,draft_id,scope)
            yield DraftTransaction(self,c,actor,row,now)

    def read(self,actor,draft_id):
        with self.transaction(actor,draft_id,'draft:read') as tx:
            result=tx.current()
            asr=self._asr_status(tx)
            if asr:result['asr_tasks']=asr
            undo=tx.latest_medication_undo()
            if undo is not None:result['medication_delete_undo']=undo
            source_undos=tx.source_revision_undo_options(result.get('snapshot'))
            if source_undos:result['source_revision_undos']=source_undos
            tx.ensure_valid()
            return result

    def list_drafts(self,actor,*,offset=0):
        """Metadata plus a short chief-complaint preview (so the doctor recognises the patient), scoped and live
        at query time; opening rechecks access. The preview is the owner's own current-revision text, ≤20 chars."""
        require(type(offset) is int and 0 <= offset <= 100000,'invalid_page',422)
        with self.engine.begin() as c:
            self._member(c,actor,'draft:read')
            t=self.t['drafts'];rv=self.t['draft_revisions']
            rows=list(c.execute(select(t.c.id,t.c.revision,t.c.expires_at,t.c.visit_type,t.c.template_hash,rv.c.snapshot)
                .select_from(t.outerjoin(rv,and_(rv.c.draft_id==t.c.id,rv.c.revision==t.c.revision)))
                .where(t.c.workspace_id==actor.workspace_id,t.c.doctor_id==actor.doctor_id,
                       t.c.deleted.is_(False),t.c.expires_at>func.clock_timestamp())
                .order_by(t.c.expires_at.desc(),t.c.id.desc()).offset(offset).limit(51)).mappings())
            return {'items':[dict(draft_id=r['id'],revision=r['revision'],
                    expires_at=iso(r['expires_at']),visit_type=r['visit_type'],template_hash=r['template_hash'],preview=list_preview(r['snapshot'])) for r in rows[:50]],
                    'next_offset':offset+50 if len(rows)>50 else None}

    def list_devices(self,actor):
        with self.engine.begin() as c:
            self._member(c,actor,'draft:read')
            t=self.t['devices']
            return [dict(row) for row in c.execute(select(t.c.id,t.c.host_profile,t.c.profile_version,t.c.max_codepoints)
                .where(t.c.workspace_id==actor.workspace_id,t.c.doctor_id==actor.doctor_id,t.c.enabled.is_(True))
                .order_by(t.c.id)).mappings()]

    CLIPBOARD_PROFILE=('plain_lines','clipboard-1',20000)

    def ensure_clipboard_device(self,actor,profile_version=None):
        """过渡输出 until the BLE hub ships: a per-doctor virtual output device for the doctor's own clipboard.
        Output still goes through prepare + confirm (QC, body/output hash binding, audit); only the doctor's
        confirmed text is ever copied. Idempotent."""
        profile,version,limit=self.CLIPBOARD_PROFILE
        # A hospital output format ('his:<id>@<v>') is a separate device, so confirmations stay bound to the format used.
        if profile_version is not None:require(profile_version==version or (str(profile_version).startswith('his:') and len(profile_version)<=32),'unsupported_host_profile',422);version=profile_version
        with self.engine.begin() as c:
            self._member(c,actor,'draft:write',exclusive=True)
            t=self.t['devices']
            row=c.execute(select(t.c.id).where(t.c.workspace_id==actor.workspace_id,t.c.doctor_id==actor.doctor_id,
                t.c.host_profile==profile,t.c.profile_version==version,t.c.enabled.is_(True))).first()
            if row:return {'device_id':row[0]}
            device_id=str(uuid4())
            c.execute(t.insert().values(id=device_id,workspace_id=actor.workspace_id,doctor_id=actor.doctor_id,enabled=True,
                host_profile=profile,profile_version=version,max_codepoints=limit))
            return {'device_id':device_id}

    def job_status(self,actor,draft_id):
        with self.transaction(actor,draft_id,'draft:read') as tx:
            j,r,f=self.t['jobs'],self.t['recordings'],self.t['recording_finals']
            rows=tx.c.execute(select(j.c.id,j.c.state,j.c.attempts,j.c.error_code,r.c.base_revision,f.c.payload)
                .join(r,r.c.id==j.c.recording_id)
                .join(f,and_(f.c.recording_id==j.c.recording_id,f.c.transcript_revision==j.c.transcript_revision))
                .where(j.c.draft_id==draft_id).order_by(r.c.expires_at,j.c.id)).mappings().all()
            out=[]
            for row in rows:
                item={k:row[k] for k in ('id','state','attempts','error_code')}
                # 先出原文: the verbatim transcript is readable while extraction still runs, so the doctor can
                # start reading instead of waiting. Once a job completes its text is in the snapshot instead.
                if row['state'] in ('pending','running'):
                    item['transcript']=''.join(seg['text'] for seg in row['payload']['segments'])
                    item['kind']='initial' if row['base_revision']==1 else 'append'
                out.append(item)
            return out

    def create(self,actor,request,template_hash):
        request=parse('requests','CreateDraft',request)
        with self.engine.begin() as c:
            self._member(c,actor,'draft:write',exclusive=True)
            table=self.t['create_requests']
            saved=c.execute(select(table).where(table.c.workspace_id==actor.workspace_id,table.c.doctor_id==actor.doctor_id,table.c.request_id==request['request_id'])).mappings().first()
            if saved:
                require(saved['digest']==digest(request),'idempotency_conflict')
                row,_=self._draft(c,actor,saved['draft_id'])
                return dict(draft_id=row['id'],revision=1,expires_at=iso(row['expires_at']))
            now=c.execute(select(func.clock_timestamp())).scalar_one()
            draft_id=str(uuid4())
            c.execute(self.t['drafts'].insert().values(id=draft_id,workspace_id=actor.workspace_id,doctor_id=actor.doctor_id,
                revision=1,expires_at=now+timedelta(hours=24),template_hash=template_hash,visit_type=request['visit_type']))
            c.execute(table.insert().values(workspace_id=actor.workspace_id,doctor_id=actor.doctor_id,request_id=request['request_id'],digest=digest(request),draft_id=draft_id))
            return dict(draft_id=draft_id,revision=1,expires_at=iso(now+timedelta(hours=24)))

    def publish_initial(self,actor,draft_id,result,*,job_id=None,lease_token=None):
        """Trusted processing adapter only; never route arbitrary client snapshots here."""
        snapshot=parse('facts','Snapshot',result['snapshot']);qc=parse('output','QCRun',result['qc'])
        with self.transaction(actor,draft_id) as tx:
            require(tx.row['revision']==1 and snapshot['revision']==2,'stale_revision')
            tx.check_write(1,None)
            require(snapshot['draft_id']==draft_id and snapshot.get('template_hash')==tx.row['template_hash'],'snapshot_binding_mismatch')
            require(snapshot['visit_type']==tx.row['visit_type'],'visit_type_mismatch')
            require(utc(snapshot['expires_at'])==tx.row['expires_at'],'ttl_mismatch')
            if job_id is not None:
                jobs=self.t['jobs'];finals=self.t['recording_finals'];recordings=self.t['recordings']
                job=tx.c.execute(select(jobs).where(jobs.c.id==job_id,jobs.c.draft_id==draft_id)).mappings().first()
                require(job is not None,'job_not_pending')
                tx.ensure_valid()
                if lease_token is None:
                    # Legacy trusted fixture/import path cannot publish a leased/retried job.
                    require(job['state']=='pending' and job['attempts']==0,'job_lease_required')
                else:
                    require(job['state']=='running' and job['lease_token']==lease_token
                            and job['lease_until']>tx.now,'job_lease_lost')
                recording=tx.c.execute(select(recordings).where(recordings.c.id==job['recording_id'])).mappings().one()
                final=tx.c.execute(select(finals.c.payload).where(finals.c.recording_id==job['recording_id'],
                    finals.c.transcript_revision==job['transcript_revision'])).scalar_one()
                require(recording['base_revision']==1 and any(source['kind']=='audio'
                    and source.get('recording_id')==job['recording_id'] and source['source_id']==recording['source_id']
                    and source['source_revision']==job['transcript_revision'] and source['segments']==final['segments']
                    for source in snapshot['sources']),'job_source_mismatch')
                tx.ensure_valid()
                if lease_token is not None:require(job['lease_until']>tx.now,'job_lease_lost')
                tx.c.execute(update(jobs).where(jobs.c.id==job_id).values(state='completed',lease_token=None,lease_until=None,error_code=None))
            else:
                require(not tx.processing_pending(),'processing_pending')
            tx.write_revision(snapshot,qc)
            if lease_token is not None:
                tx.ensure_valid()
                require(job['lease_until']>tx.now,'job_lease_lost')
            tx.audit('processed',2)
            return tx.current()

    def publish_append(self,actor,draft_id,source,batch,*,policy,job_id,lease_token):
        """Trusted worker only: append one transcribed recording as a new source onto the CURRENT snapshot.
        The job, recording and final must match the source exactly; the lease must still be held."""
        from ...domain.append import append_source
        with self.transaction(actor,draft_id) as tx:
            jobs=self.t['jobs'];finals=self.t['recording_finals'];recordings=self.t['recordings']
            job=tx.c.execute(select(jobs).where(jobs.c.id==job_id,jobs.c.draft_id==draft_id)).mappings().first()
            require(job is not None,'job_not_pending')
            tx.ensure_valid()
            require(job['state']=='running' and job['lease_token']==lease_token and job['lease_until']>tx.now,'job_lease_lost')
            recording=tx.c.execute(select(recordings).where(recordings.c.id==job['recording_id'])).mappings().one()
            final=tx.c.execute(select(finals.c.payload).where(finals.c.recording_id==job['recording_id'],
                finals.c.transcript_revision==job['transcript_revision'])).scalar_one()
            require(recording['base_revision']>1 and tx.row['revision']>=recording['base_revision']
                    and source.get('recording_id')==recording['id'] and source['source_id']==recording['source_id']
                    and source['source_revision']==job['transcript_revision'] and source['segments']==final['segments'],'job_source_mismatch')
            require(not tx.row['active_input'],'input_active')
            current=tx.current();require('snapshot' in current,'draft_not_ready')
            result=append_source(current['snapshot'],source,batch,policy=policy)
            tx.ensure_valid()
            require(job['lease_until']>tx.now,'job_lease_lost')
            tx.c.execute(update(jobs).where(jobs.c.id==job_id).values(state='completed',lease_token=None,lease_until=None,error_code=None))
            tx.write_revision(result['snapshot'],result['qc'])
            tx.audit('append_published',result['snapshot']['revision'])
            return dict(revision=result['snapshot']['revision'],added=result['added'],held=result['held'])

    def issue_capture_grant(self,actor,draft_id,request):
        """Capture reservation. base_revision 1 is the initial dictation; a later revision reserves an
        append (补录) to the current draft. Never authorizes arbitrary transcript input."""
        require(isinstance(request,dict) and set(request) in ({'request_id','base_revision'},{'request_id','base_revision','continuation'}),'invalid_contract',422)
        try:
            require(isinstance(request['request_id'],str) and str(UUID(request['request_id']))==request['request_id'],'invalid_contract',422)
            if 'continuation' in request:
                require(isinstance(request['continuation'],str) and str(UUID(request['continuation']))==request['continuation'],'invalid_contract',422)
        except (ValueError,TypeError,AttributeError):
            raise ApplicationError('invalid_contract',422) from None
        require(type(request['base_revision']) is int and request['base_revision']>=1,'invalid_contract',422)
        if 'continuation' in request:return self._continuation_grant(actor,draft_id,request)
        base=request['base_revision']
        with self.transaction(actor,draft_id) as tx:
            tx.check_write(base,None)
            prior=tx.replay('capture-grant',request)
            if prior:
                require(prior['state']=='issued','capture_grant_closed',410)
                require(utc(prior['expires_at'])>tx.now,'capture_grant_expired',410)
                return dict(prior)
            require(not tx.processing_pending(),'processing_pending')
            if base==1:
                # A final can exist while its job is cancelled: do not overwrite that source.
                require(tx.c.execute(select(self.t['recordings'].c.id).where(
                    self.t['recordings'].c.draft_id==draft_id)).first() is None,'initial_capture_only')
            else:
                require('snapshot' in tx.current(),'draft_not_ready')
            result=dict(grant_id=str(uuid4()),recording_id=str(uuid4()),source_id=str(uuid4()),
                        draft_id=draft_id,base_revision=base,state='issued',
                        expires_at=iso(min(tx.row['expires_at'],tx.now+timedelta(seconds=120))),
                        recording_expires_at=iso(min(tx.row['expires_at'],tx.now+timedelta(minutes=30))))
            tx.remember('capture-grant',request,result)
            tx.audit('capture_granted',base)
            return result

    MAX_SEGMENTS=10

    def _continuation_grant(self,actor,draft_id,request):
        """接续录音: the doctor kept talking past one segment's 60 s. The next segment continues the recording
        it names, without waiting for that one to be transcribed or for the draft to move on. It is applied as an
        append (补录) at the first revision that has content, so it never replaces or races the first draft.
        Only one grant is open at a time and a dictation has at most MAX_SEGMENTS segments."""
        with self.transaction(actor,draft_id) as tx:
            require(not tx.row['active_input'],'input_active')
            prior=tx.replay('capture-grant',request)
            if prior:
                require(prior['state']=='issued','capture_grant_closed',410)
                require(utc(prior['expires_at'])>tx.now,'capture_grant_expired',410)
                return dict(prior)
            r=self.t['recordings']
            previous=tx.c.execute(select(r.c.id).where(r.c.draft_id==draft_id,r.c.id==request['continuation'],r.c.expires_at>tx.now)).first()
            require(previous is not None,'continuation_unavailable',409)
            count=tx.c.execute(select(func.count()).select_from(r).where(r.c.draft_id==draft_id)).scalar_one()
            require(count<self.MAX_SEGMENTS,'too_many_segments',409)
            require(not tx.capture_pending(),'recording_busy')
            base=max(2,tx.row['revision'])
            result=dict(grant_id=str(uuid4()),recording_id=str(uuid4()),source_id=str(uuid4()),
                        draft_id=draft_id,base_revision=base,state='issued',continuation=True,
                        expires_at=iso(min(tx.row['expires_at'],tx.now+timedelta(seconds=120))),
                        recording_expires_at=iso(min(tx.row['expires_at'],tx.now+timedelta(minutes=30))))
            tx.remember('capture-grant',request,result)
            tx.audit('capture_granted',tx.row['revision'])
            return result

    def cancel_capture_grant(self,actor,draft_id,grant_id):
        with self.transaction(actor,draft_id) as tx:
            record=tx.capture_grant(grant_id)
            ref=dict(record['result_ref'])
            require(ref['state']!='completed','capture_grant_closed',410)
            if ref['state']=='cancelled':return {'status':'cancelled'}
            ref['state']='cancelled'
            tx.update_capture_grant(record,ref)
            tx.audit('capture_cancelled',tx.row['revision'])
            return {'status':'cancelled'}

    def check_capture_upload(self,actor,draft_id,grant_id):
        with self.transaction(actor,draft_id) as tx:
            ref=dict(tx.capture_grant(grant_id)['result_ref'])
            require(ref['state'] in ('issued','completed'),'capture_grant_closed',410)
            if ref['state']=='issued':
                tx.check_capture_revision(ref['base_revision'])
                require(utc(ref['expires_at'])>tx.now,'capture_grant_expired',410)
            else:
                r=self.t['recordings']
                recording=tx.c.execute(select(r).where(r.c.id==ref['recording_id'])).mappings().first()
                finals=self.t['recording_finals']
                consumed=tx.c.execute(select(finals.c.recording_id).where(finals.c.recording_id==ref['recording_id'])).first()
                require(recording is not None and (consumed is not None or recording['expires_at']>tx.now),'recording_expired',410)
            tx.ensure_valid()
            return ref

    def store_capture_wav(self,actor,draft_id,grant_id,content):
        from ..capture.wav import inspect_wav
        info=inspect_wav(content)
        return self.complete_capture_grant(actor,draft_id,grant_id,audio_sha256=info['audio_sha256'],
            audio_bytes=info['audio_bytes'],last_chunk_seq=0,audio_content=content)

    def next_transcription(self,*,exclude=()):
        raise ApplicationError('durable_asr_claim_required',409)

    def _asr_can_retry(self,tx,task):
        r,a=self.t['recordings'],self.t['capture_audio']
        return ((task['state']=='unknown' or (task['state']=='failed' and task['error_code']=='asr_context_revoked')) and task['max_attempts'] is not None
            and task['attempts']<task['max_attempts'] and task['provider_hash'] is not None
            and tx.c.execute(select(r.c.id).join(a,a.c.recording_id==r.c.id).where(
                r.c.id==task['recording_id'],r.c.expires_at>tx.now,a.c.expires_at>tx.now)).first() is not None)

    def _asr_status(self,tx):
        t=self.t['asr_tasks']
        rows=tx.c.execute(select(t).where(t.c.draft_id==tx.row['id']).order_by(t.c.recording_id)).mappings().all()
        return [parse('handoff','ASRTaskStatus',dict(
            **{k:row[k] for k in ('recording_id','state','attempts','error_code')},
            can_retry=not tx.row['active_input'] and self._asr_can_retry(tx,row),
            can_cancel=not tx.row['active_input'] and row['state'] not in ('completed','cancelled'))) for row in rows]

    def asr_status(self,actor,draft_id):
        with self.transaction(actor,draft_id,'draft:read') as tx:
            result=self._asr_status(tx)
            tx.ensure_valid()
            return result

    def resolve_asr(self,actor,draft_id,request):
        request=parse('requests','ResolveASR',request)
        with self.transaction(actor,draft_id) as tx:
            previous=tx.replay('resolve-asr',request)
            if previous is not None:return previous
            tx.check_write(request['base_revision'],request.get('expected_confirmation_id'))
            t=self.t['asr_tasks'];rid=request['recording_id']
            task=tx.c.execute(select(t).where(t.c.recording_id==rid,t.c.draft_id==draft_id).with_for_update()).mappings().first()
            require(task is not None,'recording_not_found',404)
            require(task['state']==request['expected_state'] and task['attempts']==request['expected_attempts'],'asr_state_changed')
            require(task['state'] not in ('completed','cancelled'),'asr_state_changed')
            tx.ensure_valid()
            if request['action']=='retry':
                require(self._asr_can_retry(tx,task),'asr_retry_unavailable')
                require(task['state']=='unknown' or request.get('without_memory') is True,'asr_context_revoked')
                tx.c.execute(update(t).where(t.c.recording_id==rid).values(state='queued',
                    lease_token=None,lease_until=None,dispatched=False,available_at=tx.now,error_code=None))
                if request.get('without_memory') is True:
                    tx.c.execute(update(t).where(t.c.recording_id==rid).values(context=None,context_frozen=True,context_authorization=None))
            else:
                tx.c.execute(update(t).where(t.c.recording_id==rid).values(state='cancelled',
                    lease_token=None,lease_until=None,result=None,context=None,error_code=None))
                if task['lease_token']:
                    a=self.t['asr_attempts']
                    tx.c.execute(update(a).where(a.c.id==task['lease_token']).values(outcome='cancelled'))
                r=self.t['recordings'];a=self.t['capture_audio']
                tx.c.execute(update(r).where(r.c.id==rid).values(expires_at=tx.now))
                tx.c.execute(delete(a).where(a.c.recording_id==rid))
            result={'recording_id':rid,'action':request['action'],'status':'accepted'}
            tx.audit('asr_'+request['action'],tx.row['revision'])
            tx.remember('resolve-asr',request,result)
            return result

    def purge_expired_audio(self,*,batch_size=100):
        require(type(batch_size) is int and 1<=batch_size<=1000,'invalid_batch_size',422)
        # ASR results/context have recording deadlines; clean even when audio was already removed.
        with self.engine.begin() as c:
            d,r,t=self.t['drafts'],self.t['recordings'],self.t['asr_tasks']
            ids=c.execute(select(d.c.id).where(select(t.c.recording_id).join(r,r.c.id==t.c.recording_id)
                .where(t.c.draft_id==d.c.id,t.c.state.not_in(('completed','cancelled','expired')),
                       or_(r.c.expires_at<=func.clock_timestamp(),d.c.expires_at<=func.clock_timestamp())).exists())
                .limit(batch_size).with_for_update(skip_locked=True)).scalars().all()
            for ident in ids:
                c.execute(update(t).where(t.c.draft_id==ident,t.c.state.not_in(('completed','cancelled','expired')),
                    or_(t.c.recording_id.in_(select(r.c.id).where(r.c.expires_at<=func.clock_timestamp())),
                        select(d.c.expires_at).where(d.c.id==ident).scalar_subquery()<=func.clock_timestamp()))
                    .values(state='expired',lease_token=None,lease_until=None,result=None,context=None))
        require(type(batch_size) is int and 1<=batch_size<=1000,'invalid_batch_size',422)
        with self.engine.begin() as c:
            t=self.t['capture_audio']
            ids=list(c.execute(select(t.c.recording_id).where(t.c.expires_at<=func.clock_timestamp())
                .order_by(t.c.expires_at).limit(batch_size).with_for_update(skip_locked=True)).scalars())
            if ids:c.execute(delete(t).where(t.c.recording_id.in_(ids)))
            return len(ids)

    def complete_capture_grant(self,actor,draft_id,grant_id,*,audio_sha256,audio_bytes,last_chunk_seq,audio_content=None):
        """Trusted adapter only, after independent byte/codec/duration validation.

        No HTTP route accepts this metadata from the client. Expired grants cannot
        create recordings; replay of a completed upload returns its original IDs.
        """
        require(type(audio_bytes) is int and 0<audio_bytes<=16777216
                and type(last_chunk_seq) is int and 0<=last_chunk_seq<4096
                and isinstance(audio_sha256,str) and len(audio_sha256)==64
                and all(c in '0123456789abcdef' for c in audio_sha256),'invalid_audio',422)
        meta=dict(audio_sha256=audio_sha256,audio_bytes=audio_bytes,last_chunk_seq=last_chunk_seq)
        with self.transaction(actor,draft_id) as tx:
            record=tx.capture_grant(grant_id);ref=dict(record['result_ref'])
            if ref['state']=='completed':
                require(ref['audio']==meta,'idempotency_conflict')
                if audio_content is not None:
                    final=self.t['recording_finals']
                    if tx.c.execute(select(final.c.recording_id).where(final.c.recording_id==ref['recording_id'])).first():
                        return {k:ref[k] for k in ('recording_id','source_id')}
                    audio=self.t['capture_audio']
                    require(tx.c.execute(select(audio.c.recording_id).where(audio.c.recording_id==ref['recording_id'],audio.c.expires_at>tx.now)).first() is not None,'audio_unavailable',410)
                return {k:ref[k] for k in ('recording_id','source_id')}
            require(ref['state']=='issued','capture_grant_closed',410)
            require(utc(ref['expires_at'])>tx.now,'capture_grant_expired',410)
            tx.check_capture_revision(ref['base_revision'])
            r=self.t['recordings']
            if ref['base_revision']==1:
                require(tx.c.execute(select(r.c.id).where(r.c.draft_id==draft_id)).first() is None,'recording_busy')
            elif not ref.get('continuation'):
                require(not tx.recording_in_flight(),'recording_busy')
            tx.c.execute(r.insert().values(id=ref['recording_id'],draft_id=draft_id,source_id=ref['source_id'],
                base_revision=ref['base_revision'],expires_at=utc(ref['recording_expires_at']),**meta))
            if audio_content is not None:
                tx.c.execute(self.t['capture_audio'].insert().values(recording_id=ref['recording_id'],content=audio_content,expires_at=utc(ref['recording_expires_at'])))
                tx.c.execute(self.t['asr_tasks'].insert().values(recording_id=ref['recording_id'],draft_id=draft_id,state='queued'))
            ref.update(state='completed',audio=meta)
            tx.update_capture_grant(record,ref)
            tx.audit('capture_uploaded',tx.row['revision'])
            return {k:ref[k] for k in ('recording_id','source_id')}

    def register_recording(self,actor,draft_id,*,recording_id,source_id,base_revision,audio_sha256,audio_bytes,last_chunk_seq):
        """Trusted upload-completion adapter supplies independently checked audio metadata."""
        with self.transaction(actor,draft_id) as tx:
            tx.check_write(base_revision,None)
            require(not tx.capture_pending(),'recording_busy')
            require(audio_bytes>0 and last_chunk_seq>=0,'invalid_audio',422)
            table=self.t['recordings']
            c=tx.c
            active=c.execute(select(table.c.id).where(table.c.draft_id==draft_id,table.c.expires_at>tx.now)).first()
            require(active is None,'recording_busy')
            c.execute(table.insert().values(id=recording_id,draft_id=draft_id,source_id=source_id,base_revision=base_revision,
                expires_at=min(tx.row['expires_at'],tx.now+timedelta(minutes=30)),audio_sha256=audio_sha256,audio_bytes=audio_bytes,last_chunk_seq=last_chunk_seq))

    def accept_final(self,gateway,payload):
        with self.engine.begin() as c:
            return self._accept_final(c,gateway,payload)

    def _accept_final(self,c,gateway,payload,*,asr_lease=None):
        """Shared transaction body for gateway final and durable ASR result delivery."""
        payload=parse('handoff','Final',payload)
        require(isinstance(gateway,GatewayContext) and gateway.service_id in self.gateway_services,'gateway_forbidden',403)
        d=self.t['drafts']
        owner=c.execute(select(d.c.workspace_id,d.c.doctor_id).where(d.c.id==payload['draft_id'],d.c.workspace_id==gateway.workspace_id)).first()
        require(owner is not None,'not_found',404)
        actor=ActorContext(owner.workspace_id,owner.doctor_id,frozenset({'draft:write'}))
        row,now=self._draft(c,actor,payload['draft_id'])
        tx=DraftTransaction(self,c,actor,row,now)
        rt=self.t['recordings'];ft=self.t['recording_finals']
        recording=c.execute(select(rt).where(rt.c.id==payload['recording_id'],rt.c.draft_id==row['id'])).mappings().first()
        require(recording is not None,'recording_not_found',404)
        require(recording['source_id']==payload['source_id'] and recording['base_revision']==payload['base_revision'],'recording_binding_mismatch')
        require(all(recording[k]==payload[k] for k in ('audio_sha256','audio_bytes','last_chunk_seq')),'audio_mismatch',422)
        require(digest(payload['segments'])==payload['transcript_digest'],'transcript_digest_mismatch',422)
        require(len({s['segment_id'] for s in payload['segments']})==len(payload['segments']),'duplicate_segment',422)
        content=digest({k:v for k,v in payload.items() if k!='request_id'})
        at=self.t['asr_tasks']
        task=c.execute(select(at).where(at.c.recording_id==payload['recording_id']).with_for_update()).mappings().first()
        if task is not None and task['state']!='completed':
            require(asr_lease is not None and task['state']=='result_ready' and task['lease_token']==asr_lease
                and task['lease_until']>now and task['result']==payload,'asr_lease_lost')
        prior=tx.replay('final',payload)
        if prior:return prior
        same=c.execute(select(ft).where(ft.c.recording_id==payload['recording_id'],ft.c.transcript_revision==payload['transcript_revision'])).mappings().first()
        if same:
            require(same['digest']==content,'idempotency_conflict')
            receipt=dict(same['receipt']);receipt['request_id']=payload['request_id']
        else:
            require(recording['expires_at']>now,'recording_expired',410)
            tx.check_capture_revision(payload['base_revision'])
            require(payload['transcript_revision']==1,'unsupported_transcript_revision',422)
            job_id=str(uuid4())
            receipt={k:payload[k] for k in ('request_id','recording_id','source_id','transcript_revision','transcript_digest')}
            receipt.update(job_id=job_id,status='persisted')
            c.execute(ft.insert().values(recording_id=payload['recording_id'],transcript_revision=payload['transcript_revision'],digest=content,payload=payload,receipt=receipt))
            c.execute(self.t['jobs'].insert().values(id=job_id,draft_id=row['id'],recording_id=payload['recording_id'],transcript_revision=payload['transcript_revision'],state='pending'))
            tx.audit('final_persisted',row['revision'])
        c.execute(delete(self.t['capture_audio']).where(self.t['capture_audio'].c.recording_id==payload['recording_id']))
        # Metadata only; no clinical text in idempotency records.
        if task is not None:
            c.execute(update(at).where(at.c.recording_id==payload['recording_id']).values(state='completed',
                lease_token=None,lease_until=None,result=None,context=None,error_code=None))
        tx.remember('final',payload,receipt)
        return receipt

    def cancel_recording(self,actor,draft_id,recording_id,*,base_revision,expected_confirmation_id=None):
        """Explicit owner cancellation of unconsumed input, fenced by current draft state."""
        with self.transaction(actor,draft_id) as tx:
            tx.check_write(base_revision,expected_confirmation_id)
            r,j=self.t['recordings'],self.t['jobs']
            recording=tx.c.execute(select(r).where(r.c.id==recording_id,r.c.draft_id==draft_id)).mappings().first()
            require(recording is not None,'recording_not_found',404)
            tx.c.execute(update(j).where(j.c.recording_id==recording_id,j.c.state.not_in(('completed','cancelled'))).values(state='cancelled'))
            at=self.t['asr_tasks']
            tx.c.execute(update(at).where(at.c.recording_id==recording_id,at.c.state!='completed').values(
                state='cancelled',lease_token=None,lease_until=None,result=None,context=None))
            tx.c.execute(update(r).where(r.c.id==recording_id).values(expires_at=tx.now))
            tx.c.execute(delete(self.t['capture_audio']).where(self.t['capture_audio'].c.recording_id==recording_id))
            tx.audit('recording_cancelled',tx.row['revision'])

    def purge_expired(self, *, batch_size=100):
        """Trusted maintenance entry point; bounded, locked deletion, no owner session.

        Expired input cannot authorize output. Scrub content even when its stale
        active_input flag remains set; a deleted tombstone blocks late callbacks.
        """
        require(type(batch_size) is int and 1 <= batch_size <= 1000,'invalid_batch_size',422)
        with self.engine.begin() as c:
            d=self.t['drafts']
            rows=c.execute(select(d).where(d.c.expires_at<=func.clock_timestamp(),d.c.deleted.is_(False))
                .order_by(d.c.expires_at,d.c.id).limit(batch_size).with_for_update(skip_locked=True)).mappings().all()
            now=c.execute(select(func.clock_timestamp())).scalar_one()
            for row in rows:
                actor=ActorContext(row['workspace_id'],row['doctor_id'],frozenset())
                DraftTransaction(self,c,actor,dict(row),now).scrub()
            return len(rows)

    def delete_draft(self,actor,draft_id):
        with self.engine.begin() as c:
            row,now=self._draft(c,actor,draft_id,allow_expired=True)
            require(not row['active_input'],'input_active')
            DraftTransaction(self,c,actor,row,now).scrub()


class DraftTransaction:
    def __init__(self,repo,connection,actor,row,now):
        self.repo=repo;self.c=connection;self.actor=actor;self.row=row;self.now=now;self.t=repo.t

    def ensure_valid(self):
        self.now=self.c.execute(select(func.clock_timestamp())).scalar_one()
        require(not self.row['deleted'] and self.row['expires_at']>self.now,'draft_expired',410)

    def current(self):
        table=self.t['draft_revisions']
        r=self.c.execute(select(table).where(table.c.draft_id==self.row['id'],table.c.revision==self.row['revision'])).mappings().first()
        if r is None:
            recovery=self.initial_recovery()
            self.ensure_valid()
            return dict(draft_id=self.row['id'],revision=self.row['revision'],phase='REVIEW_EMPTY',
                        expires_at=iso(self.row['expires_at']),initial_recovery=recovery)
        return dict(snapshot=r['snapshot'],qc=r['qc'],confirmation_id=self.row['confirmation_id'])

    def initial_recovery(self):
        j,r,f=(self.t[k] for k in ('jobs','recordings','recording_finals'))
        # Dictation order (continuation segments after the first), so recovered text reads as spoken.
        jobs=self.c.execute(select(j).join(r,r.c.id==j.c.recording_id).where(j.c.draft_id==self.row['id'])
            .order_by(r.c.expires_at,j.c.id)).mappings().all()
        sources=[]
        for job in jobs:
            recording=self.c.execute(select(r).where(r.c.id==job['recording_id'],r.c.draft_id==self.row['id'])).mappings().one()
            final=self.c.execute(select(f.c.payload).where(f.c.recording_id==recording['id'],
                f.c.transcript_revision==job['transcript_revision'])).scalar_one()
            sources.append(dict(source_id=recording['source_id'],source_revision=job['transcript_revision'],
                kind='audio',recording_id=recording['id'],segments=final['segments'],expires_at=iso(self.row['expires_at'])))
        unfinished=self.c.execute(select(r.c.id).where(r.c.draft_id==self.row['id'],r.c.expires_at>self.now,
            ~select(f.c.recording_id).where(f.c.recording_id==r.c.id).exists())).first()
        available=(self.row['revision']==1 and bool(jobs) and any(job['state']=='failed' for job in jobs)
            and all(job['state'] in ('failed','cancelled') for job in jobs) and unfinished is None and not self.capture_pending())
        return dict(available=available,sources=sources)

    def latest_medication_undo(self):
        table=self.t['idempotency_records']
        record=self.c.execute(select(table.c.request_id,table.c.result_ref).where(
            table.c.workspace_id==self.actor.workspace_id,table.c.draft_id==self.row['id'],table.c.route=='delete-medication')
            .order_by(table.c.result_ref['revision'].as_integer().desc()).limit(1)).mappings().first()
        if record is None:return None
        ref=record['result_ref']
        if 'item_id' not in ref or 'undone_by' in ref:return None
        before=self.revision_at(ref['revision']-1)['snapshot']
        facts=[f for f in before['facts'] if f['item_id']==ref['item_id'] and f['field_key'].startswith('plan.medications.')]
        return dict(delete_request_id=record['request_id'],deleted_revision=ref['revision'],facts=facts)

    def source_revision_undo_options(self,snapshot):
        """Bounded owner-only restore previews; the mutation rechecks every dependency."""
        if snapshot is None:return []
        from ...domain.review_events import fingerprint,validate_events
        from ...domain.facts import revoked_source_revision_ids
        events=validate_events(snapshot);revoked=revoked_source_revision_ids(snapshot['draft_id'],events)
        facts={f['fact_id']:f for f in snapshot['facts']}
        candidates=[]
        for event in sorted(events,key=lambda e:e['revision'],reverse=True):
            if event['kind']!='revise_source' or event['event_id'] in revoked:continue
            review=event['fact_reviews'][0];fact=facts.get(review['fact_id'])
            if fact is None or fingerprint(fact)!=review['fingerprint']:continue
            candidates.append(event)
            if len(candidates)==32:break
        if not candidates:return []
        t=self.t['draft_revisions']
        history=dict(self.c.execute(select(t.c.revision,t.c.snapshot).where(t.c.draft_id==self.row['id'],
            t.c.revision.in_([e['revision']-1 for e in candidates]))).all())
        result=[]
        for event in candidates:
            fid=event['fact_reviews'][0]['fact_id']
            before=history.get(event['revision']-1)
            old=next((f for f in (before or {}).get('facts',[]) if f['fact_id']==fid),None)
            if old is not None:result.append(dict(revise_request_id=event['event_id'],revised_revision=event['revision'],
                                                 fact_id=fid,before_fact=old))
        return result

    def revision_at(self,revision):
        table=self.t['draft_revisions']
        record=self.c.execute(select(table).where(table.c.draft_id==self.row['id'],table.c.revision==revision)).mappings().first()
        require(record is not None,'revision_not_found',404)
        return dict(snapshot=record['snapshot'],qc=record['qc'],confirmation_id=None)

    def capture_grant(self,grant_id):
        t=self.t['idempotency_records']
        record=self.c.execute(select(t).where(t.c.workspace_id==self.actor.workspace_id,
            t.c.draft_id==self.row['id'],t.c.route=='capture-grant',
            t.c.result_ref['grant_id'].as_string()==grant_id)).mappings().first()
        require(record is not None,'capture_grant_not_found',404)
        return record

    def update_capture_grant(self,record,ref):
        t=self.t['idempotency_records']
        self.c.execute(update(t).where(t.c.workspace_id==self.actor.workspace_id,
            t.c.draft_id==self.row['id'],t.c.route=='capture-grant',
            t.c.request_id==record['request_id']).values(result_ref=ref))

    def capture_pending(self):
        t=self.t['idempotency_records']
        refs=self.c.execute(select(t.c.result_ref).where(t.c.workspace_id==self.actor.workspace_id,
            t.c.draft_id==self.row['id'],t.c.route=='capture-grant',
            t.c.result_ref['state'].as_string()=='issued')).scalars()
        return any(utc(ref['expires_at'])>self.now for ref in refs)

    def processing_pending(self):
        r,j,f=self.t['recordings'],self.t['jobs'],self.t['recording_finals']
        # A failed initial job keeps the draft in recovery; a failed append job (text already kept or lost
        # after two publication rejections) must not block the draft forever.
        queued=self.c.execute(select(j.c.id).join(r,j.c.recording_id==r.c.id).where(j.c.draft_id==self.row['id'],
            j.c.state.not_in(('completed','cancelled')),~((j.c.state=='failed')&(r.c.base_revision>1)))).first()
        unfinished=self.c.execute(select(r.c.id).where(r.c.draft_id==self.row['id'],
            r.c.expires_at>self.now,~select(f.c.recording_id).where(f.c.recording_id==r.c.id).exists())).first()
        at=self.t['asr_tasks']
        unresolved=self.c.execute(select(at.c.recording_id).where(at.c.draft_id==self.row['id'],at.c.state.not_in(('completed','cancelled')))).first()
        return queued is not None or unfinished is not None or unresolved is not None or self.capture_pending()

    def check_capture_revision(self,base_revision):
        """Initial capture keeps strict CAS on revision 1. An append only needs the draft to be at or past
        the revision it was granted on: the doctor may keep editing while the recording is transcribed."""
        if base_revision==1:
            return self.check_write(1,None)
        require(not self.row['active_input'],'input_active')
        if base_revision==2 and self.row['revision']==1:
            # Continuation segment of a dictation whose first draft is not published yet (only continuation
            # grants target revision 2 while the draft is still at 1); it waits for that draft in the job queue.
            r=self.t['recordings']
            require(self.c.execute(select(r.c.id).where(r.c.draft_id==self.row['id'],r.c.base_revision==1)).first() is not None,'stale_revision')
            return
        require(self.row['revision']>=base_revision,'stale_revision')

    def recording_in_flight(self):
        r,j,f=self.t['recordings'],self.t['jobs'],self.t['recording_finals']
        queued=self.c.execute(select(j.c.id).where(j.c.draft_id==self.row['id'],j.c.state.not_in(('completed','cancelled','failed')))).first()
        unfinished=self.c.execute(select(r.c.id).where(r.c.draft_id==self.row['id'],r.c.expires_at>self.now,
            ~select(f.c.recording_id).where(f.c.recording_id==r.c.id).exists())).first()
        return queued is not None or unfinished is not None

    def check_write(self,base_revision,expected_confirmation_id):
        require(not self.row['active_input'],'input_active')
        require(base_revision==self.row['revision'],'stale_revision')
        require(expected_confirmation_id==self.row['confirmation_id'],'confirmation_changed')

    def replay(self,route,request):
        t=self.t['idempotency_records']
        r=self.c.execute(select(t).where(t.c.workspace_id==self.actor.workspace_id,t.c.draft_id==self.row['id'],t.c.route==route,t.c.request_id==request['request_id'])).mappings().first()
        if r:
            require(r['digest']==digest(request),'idempotency_conflict')
            return r['result_ref']
        return None

    def remember(self,route,request,result_ref):
        self.c.execute(self.t['idempotency_records'].insert().values(workspace_id=self.actor.workspace_id,draft_id=self.row['id'],route=route,request_id=request['request_id'],digest=digest(request),result_ref=result_ref))

    def audit(self,kind,revision):
        self.c.execute(self.t['audit_outbox'].insert().values(event_id=str(uuid4()),draft_id=self.row['id'],workspace_id=self.actor.workspace_id,kind=kind,revision=revision,actor_id=self.actor.doctor_id))

    def write_revision(self,snapshot,qc):
        self.ensure_valid()
        require(snapshot['revision']==self.row['revision']+1,'revision_gap')
        require(qc['draft_id']==snapshot['draft_id']==self.row['id'] and qc['revision']==snapshot['revision']
                and qc['body_hash']==snapshot['body_hash'],'qc_binding_mismatch')
        self.c.execute(self.t['draft_revisions'].insert().values(draft_id=self.row['id'],revision=snapshot['revision'],snapshot=snapshot,qc=qc))
        ct=self.t['confirmations']
        self.c.execute(update(ct).where(ct.c.draft_id==self.row['id']).values(revoked=True))
        d=self.t['drafts']
        changed=self.c.execute(update(d).where(d.c.id==self.row['id'],d.c.revision==self.row['revision']).values(revision=snapshot['revision'],confirmation_id=None))
        require(changed.rowcount==1,'stale_revision')
        self.row.update(revision=snapshot['revision'],confirmation_id=None)

    def device(self,device_id):
        t=self.t['devices']
        r=self.c.execute(select(t).where(t.c.id==device_id,t.c.workspace_id==self.actor.workspace_id,t.c.doctor_id==self.actor.doctor_id).with_for_update()).mappings().first()
        require(r is not None and r['enabled'],'device_not_found',404)
        self.ensure_valid()
        return r

    def scrub(self):
        # Delete contents while retaining owner-scoped tombstone/idempotency metadata.
        rid=self.row['id'];recordings=self.t['recordings']
        record_ids=select(recordings.c.id).where(recordings.c.draft_id==rid)
        self.c.execute(delete(self.t['jobs']).where(self.t['jobs'].c.draft_id==rid))
        self.c.execute(delete(self.t['recording_finals']).where(self.t['recording_finals'].c.recording_id.in_(record_ids)))
        self.c.execute(delete(self.t['capture_audio']).where(self.t['capture_audio'].c.recording_id.in_(record_ids)))
        self.c.execute(delete(self.t['asr_tasks']).where(self.t['asr_tasks'].c.draft_id==rid))
        self.c.execute(delete(recordings).where(recordings.c.draft_id==rid))
        for name in ('confirmations','prepared_outputs','draft_revisions'):
            t=self.t[name];self.c.execute(delete(t).where(t.c.draft_id==rid))
        d=self.t['drafts'];self.c.execute(update(d).where(d.c.id==rid).values(deleted=True,confirmation_id=None,active_input=False))
        self.audit('deleted',self.row['revision'])
