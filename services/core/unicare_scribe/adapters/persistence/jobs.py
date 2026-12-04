"""Trusted worker persistence. Lock drafts before jobs, matching cancellation/delete."""
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import select,update,func,and_,or_
from .postgres import require,iso
from ...ports.identity import ActorContext


class PostgresJobs:
    def __init__(self,repository,*,lease_seconds=120,max_attempts=3):
        require(type(lease_seconds) is int and 90<=lease_seconds<=600,'invalid_lease',422)
        require(type(max_attempts) is int and 1<=max_attempts<=5,'invalid_attempt_limit',422)
        self.repo=repository;self.lease_seconds=lease_seconds;self.max_attempts=max_attempts

    def claim(self,extractor_hash):
        require(len(extractor_hash)==64 and all(c in '0123456789abcdef' for c in extractor_hash),'invalid_extractor_hash',422)
        d,j,r,f,m=(self.repo.t[k] for k in ('drafts','jobs','recordings','recording_finals','memberships'))
        with self.repo.engine.begin() as c:
            j2,r2=j.alias('initial_jobs'),r.alias('initial_recordings')
            # A continuation segment (append at revision 2) waits while the first draft is still being built;
            # if that first job fails it is released and discarded, so manual recovery can use its text.
            waiting=select(r.c.id).where(r.c.id==j.c.recording_id,r.c.base_revision>d.c.revision,
                select(j2.c.id).join(r2,r2.c.id==j2.c.recording_id).where(j2.c.draft_id==d.c.id,r2.c.base_revision==1,
                    j2.c.state.in_(('pending','running'))).exists()).exists()
            eligible=and_(or_(and_(j.c.state=='pending',j.c.available_at<=func.clock_timestamp()),
                              and_(j.c.state=='running',j.c.lease_until<=func.clock_timestamp())),~waiting)
            row=c.execute(select(d).where(d.c.deleted.is_(False),d.c.active_input.is_(False),d.c.expires_at>func.clock_timestamp(),
                select(j.c.id).where(j.c.draft_id==d.c.id,eligible).exists())
                .order_by(d.c.expires_at,d.c.id).limit(1).with_for_update(skip_locked=True)).mappings().first()
            if row is None:return None
            job=c.execute(select(j).where(j.c.draft_id==row['id'],j.c.draft_id==d.c.id,eligible).order_by(j.c.available_at,j.c.id)
                .limit(1).with_for_update(of=j)).mappings().first()
            if job is None:return None
            now=c.execute(select(func.clock_timestamp())).scalar_one()
            recording=c.execute(select(r).where(r.c.id==job['recording_id'])).mappings().one()
            active=c.execute(select(m.c.active).where(m.c.workspace_id==row['workspace_id'],m.c.doctor_id==row['doctor_id'])).scalar_one()
            error=None
            if not active:error='membership_revoked'
            elif row['expires_at']<=now:error='draft_expired'
            elif recording['base_revision']==1 and row['revision']!=1:error='unsupported_job_revision'
            elif recording['base_revision']>1 and row['revision']<recording['base_revision']:error='unsupported_job_revision'
            elif job['attempts']>=self.max_attempts:error='attempts_exhausted'
            elif job['extractor_hash'] not in (None,extractor_hash):error='extractor_configuration_changed'
            if error:
                c.execute(update(j).where(j.c.id==job['id']).values(state='failed',error_code=error,lease_token=None,lease_until=None))
                return {'discarded':True,'job_id':job['id'],'code':error}
            if row['active_input']:return None
            final=c.execute(select(f.c.payload).where(f.c.recording_id==job['recording_id'],
                f.c.transcript_revision==job['transcript_revision'])).scalar_one()
            token=str(uuid4())
            c.execute(update(j).where(j.c.id==job['id']).values(state='running',attempts=job['attempts']+1,
                lease_token=token,lease_until=min(row['expires_at'],now+timedelta(seconds=self.lease_seconds)),
                extractor_hash=extractor_hash,error_code=None))
            source=dict(source_id=recording['source_id'],source_revision=job['transcript_revision'],kind='audio',
                        recording_id=recording['id'],segments=final['segments'],expires_at=iso(row['expires_at']))
            return dict(job_id=job['id'],draft_id=row['id'],lease_token=token,template_hash=row['template_hash'],
                base_revision=recording['base_revision'],current_revision=row['revision'],attempts=job['attempts']+1,
                visit_type=row['visit_type'],source=source,expires_at=iso(row['expires_at']),
                actor=ActorContext(row['workspace_id'],row['doctor_id'],frozenset({'draft:write'})))

    def fail(self,claim,*,code,retryable):
        # Only fixed application codes are persisted; never an exception's message.
        codes={'model_timeout','model_network_error','model_unavailable','model_request_rejected',
               'model_response_too_large','invalid_model_response','source_too_large','model_output_incomplete',
               'model_output_rejected','model_revision_mismatch','processing_failed','template_unavailable',
               'publication_rejected'}
        code=code if code in codes else 'processing_failed'
        d,j=self.repo.t['drafts'],self.repo.t['jobs']
        with self.repo.engine.begin() as c:
            row=c.execute(select(d).where(d.c.id==claim['draft_id']).with_for_update()).mappings().first()
            if row is None or row['deleted']:return False
            job=c.execute(select(j).where(j.c.id==claim['job_id'],j.c.draft_id==row['id']).with_for_update()).mappings().first()
            now=c.execute(select(func.clock_timestamp())).scalar_one()
            if (job is None or job['state']!='running' or job['lease_token']!=claim['lease_token']
                or job['lease_until']<=now):return False
            again=(retryable and job['attempts']<self.max_attempts and row['expires_at']>now
                   and (row['revision']==1 or claim.get('base_revision',1)>1))
            c.execute(update(j).where(j.c.id==job['id']).values(state='pending' if again else 'failed',
                error_code=code,lease_token=None,lease_until=None,available_at=now+timedelta(seconds=2**job['attempts'])))
            return True
