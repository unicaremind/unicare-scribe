"""PostgreSQL schema version 6, including durable ASR recovery."""
import re
from sqlalchemy import (MetaData, Table, Column, String, Integer, Boolean, DateTime, LargeBinary,
                        ForeignKeyConstraint, UniqueConstraint, CheckConstraint, Index, text)
from sqlalchemy.dialects.postgresql import UUID, JSONB


def tables(schema):
    if not re.fullmatch(r'[a-z][a-z0-9_]{0,62}', schema):
        raise ValueError('invalid_database_schema')
    m=MetaData(schema=schema)
    versions=Table('schema_versions',m,Column('version',Integer,primary_key=True))
    members=Table('memberships',m,Column('workspace_id',UUID(as_uuid=False),primary_key=True),
        Column('doctor_id',UUID(as_uuid=False),primary_key=True),Column('active',Boolean,nullable=False))
    drafts=Table('drafts',m,Column('id',UUID(as_uuid=False),primary_key=True),
        Column('workspace_id',UUID(as_uuid=False),nullable=False),Column('doctor_id',UUID(as_uuid=False),nullable=False),
        Column('revision',Integer,nullable=False),Column('expires_at',DateTime(timezone=True),nullable=False),
        Column('deleted',Boolean,nullable=False,server_default='false'),Column('active_input',Boolean,nullable=False,server_default='false'),
        Column('visit_type',String(16),nullable=False),CheckConstraint("visit_type IN ('first','follow_up')"),
        Column('confirmation_id',UUID(as_uuid=False)),Column('template_hash',String(64),nullable=False),
        UniqueConstraint('id','workspace_id'),CheckConstraint('revision > 0'),
        ForeignKeyConstraint(['workspace_id','doctor_id'],[f'{schema}.memberships.workspace_id',f'{schema}.memberships.doctor_id']))
    creates=Table('create_requests',m,Column('workspace_id',UUID(as_uuid=False),primary_key=True),
        Column('doctor_id',UUID(as_uuid=False),primary_key=True),Column('request_id',UUID(as_uuid=False),primary_key=True),
        Column('digest',String(64),nullable=False),Column('draft_id',UUID(as_uuid=False),nullable=False),
        ForeignKeyConstraint(['draft_id','workspace_id'],[f'{schema}.drafts.id',f'{schema}.drafts.workspace_id']))
    revisions=Table('draft_revisions',m,Column('draft_id',UUID(as_uuid=False),primary_key=True),Column('revision',Integer,primary_key=True),
        Column('snapshot',JSONB,nullable=False),Column('qc',JSONB,nullable=False),
        ForeignKeyConstraint(['draft_id'],[f'{schema}.drafts.id']))
    devices=Table('devices',m,Column('id',UUID(as_uuid=False),primary_key=True),Column('workspace_id',UUID(as_uuid=False),nullable=False),
        Column('doctor_id',UUID(as_uuid=False),nullable=False),Column('enabled',Boolean,nullable=False),
        Column('host_profile',String(128),nullable=False),Column('profile_version',String(32),nullable=False),
        Column('max_codepoints',Integer,nullable=False),CheckConstraint('max_codepoints > 0'),
        ForeignKeyConstraint(['workspace_id','doctor_id'],[f'{schema}.memberships.workspace_id',f'{schema}.memberships.doctor_id']))
    outputs=Table('prepared_outputs',m,Column('id',UUID(as_uuid=False),primary_key=True),Column('draft_id',UUID(as_uuid=False),nullable=False),
        Column('revision',Integer,nullable=False),Column('payload',JSONB,nullable=False),Column('expires_at',DateTime(timezone=True),nullable=False),
        ForeignKeyConstraint(['draft_id','revision'],[f'{schema}.draft_revisions.draft_id',f'{schema}.draft_revisions.revision']))
    confirmations=Table('confirmations',m,Column('id',UUID(as_uuid=False),primary_key=True),Column('draft_id',UUID(as_uuid=False),nullable=False),
        Column('revision',Integer,nullable=False),Column('payload',JSONB,nullable=False),Column('revoked',Boolean,nullable=False,server_default='false'),
        ForeignKeyConstraint(['draft_id','revision'],[f'{schema}.draft_revisions.draft_id',f'{schema}.draft_revisions.revision']))
    idem=Table('idempotency_records',m,Column('workspace_id',UUID(as_uuid=False),primary_key=True),Column('draft_id',UUID(as_uuid=False),primary_key=True),
        Column('route',String(32),primary_key=True),Column('request_id',UUID(as_uuid=False),primary_key=True),
        Column('digest',String(64),nullable=False),Column('result_ref',JSONB,nullable=False),
        ForeignKeyConstraint(['draft_id','workspace_id'],[f'{schema}.drafts.id',f'{schema}.drafts.workspace_id']))
    recordings=Table('recordings',m,Column('id',UUID(as_uuid=False),primary_key=True),Column('draft_id',UUID(as_uuid=False),nullable=False),
        Column('source_id',UUID(as_uuid=False),nullable=False,unique=True),Column('base_revision',Integer,nullable=False),
        Column('expires_at',DateTime(timezone=True),nullable=False),Column('audio_sha256',String(64),nullable=False),
        Column('audio_bytes',Integer,nullable=False),Column('last_chunk_seq',Integer,nullable=False),
        ForeignKeyConstraint(['draft_id'],[f'{schema}.drafts.id']))
    audio=Table('capture_audio',m,Column('recording_id',UUID(as_uuid=False),primary_key=True),
        Column('content',LargeBinary,nullable=False),Column('expires_at',DateTime(timezone=True),nullable=False),
        CheckConstraint('octet_length(content) > 0 AND octet_length(content) <= 16777216'),
        ForeignKeyConstraint(['recording_id'],[f'{schema}.recordings.id']))
    Index('capture_audio_expiry',audio.c.expires_at)
    asr=Table('asr_tasks',m,Column('recording_id',UUID(as_uuid=False),primary_key=True),
        Column('draft_id',UUID(as_uuid=False),nullable=False),Column('state',String(32),nullable=False),
        Column('attempts',Integer,nullable=False,server_default='0'),Column('max_attempts',Integer),Column('provider_hash',String(64)),
        Column('context',String(600)),Column('context_authorization',JSONB),Column('context_frozen',Boolean,nullable=False,server_default='false'),
        Column('lease_token',UUID(as_uuid=False)),Column('lease_until',DateTime(timezone=True)),
        Column('dispatched',Boolean,nullable=False,server_default='false'),
        Column('available_at',DateTime(timezone=True),nullable=False,server_default=text('CURRENT_TIMESTAMP')),
        Column('error_code',String(64)),Column('result',JSONB),
        CheckConstraint("state IN ('queued','running','result_ready','completed','unknown','failed','cancelled','expired')"),
        CheckConstraint('attempts >= 0'),
        ForeignKeyConstraint(['draft_id'],[f'{schema}.drafts.id']),
        ForeignKeyConstraint(['recording_id'],[f'{schema}.recordings.id']))
    Table('asr_attempts',m,Column('id',UUID(as_uuid=False),primary_key=True),
        Column('recording_id',UUID(as_uuid=False),nullable=False),Column('outcome',String(32),nullable=False),
        Column('created_at',DateTime(timezone=True),nullable=False,server_default=text('CURRENT_TIMESTAMP')),
        ForeignKeyConstraint(['recording_id'],[f'{schema}.asr_tasks.recording_id'],ondelete='CASCADE'))
    Index('asr_available',asr.c.state,asr.c.available_at,asr.c.lease_until)
    finals=Table('recording_finals',m,Column('recording_id',UUID(as_uuid=False),primary_key=True),Column('transcript_revision',Integer,primary_key=True),
        Column('digest',String(64),nullable=False),Column('payload',JSONB,nullable=False),Column('receipt',JSONB,nullable=False),
        ForeignKeyConstraint(['recording_id'],[f'{schema}.recordings.id']))
    jobs=Table('jobs',m,Column('id',UUID(as_uuid=False),primary_key=True),Column('draft_id',UUID(as_uuid=False),nullable=False),
        Column('recording_id',UUID(as_uuid=False),nullable=False),Column('transcript_revision',Integer,nullable=False),
        Column('state',String(32),nullable=False),
        Column('attempts',Integer,nullable=False,server_default='0'),
        Column('lease_token',UUID(as_uuid=False)),Column('lease_until',DateTime(timezone=True)),
        Column('available_at',DateTime(timezone=True),nullable=False,server_default=text('CURRENT_TIMESTAMP')),
        Column('extractor_hash',String(64)),Column('error_code',String(64)),
        CheckConstraint('attempts >= 0'),UniqueConstraint('recording_id','transcript_revision'),
        ForeignKeyConstraint(['draft_id'],[f'{schema}.drafts.id']),ForeignKeyConstraint(['recording_id'],[f'{schema}.recordings.id']))
    outbox=Table('audit_outbox',m,Column('event_id',UUID(as_uuid=False),primary_key=True),Column('draft_id',UUID(as_uuid=False),nullable=False),
        Column('workspace_id',UUID(as_uuid=False),nullable=False),Column('kind',String(64),nullable=False),Column('revision',Integer,nullable=False),
        Column('actor_id',UUID(as_uuid=False),nullable=False),Column('created_at',DateTime(timezone=True),nullable=False,server_default=text('CURRENT_TIMESTAMP')))
    Index('drafts_expiry_pending',drafts.c.expires_at,drafts.c.id,postgresql_where=drafts.c.deleted.is_(False))
    Index('jobs_available',jobs.c.state,jobs.c.available_at,jobs.c.lease_until)
    Index('jobs_draft_state',jobs.c.draft_id,jobs.c.state)
    Index('recordings_draft_expiry',recordings.c.draft_id,recordings.c.expires_at)
    return m, {t.name:t for t in m.tables.values()}


def initialize(engine, schema):
    """Explicit migration entry point; application startup never creates tables."""
    if engine.dialect.name != 'postgresql':
        raise ValueError('postgresql_required')
    metadata,t=tables(schema)
    from sqlalchemy import inspect, select
    with engine.begin() as connection:
        existing=inspect(connection).get_table_names(schema=schema)
        if existing:
            if 'schema_versions' not in existing:
                raise ValueError('unmanaged_schema')
            versions=connection.execute(select(t['schema_versions'].c.version)).scalars().all()
            if versions != [6]:raise ValueError('unsupported_schema_version')
            if set(existing) != set(t):raise ValueError('incomplete_schema')
            return
        metadata.create_all(connection)
        connection.execute(t['schema_versions'].insert().values(version=6))


def upgrade_worker_schema(engine,schema):
    """Explicit v2 -> v3 migration. Stop writers first; never infer v1 visit types."""
    if engine.dialect.name!='postgresql':raise ValueError('postgresql_required')
    metadata,t=tables(schema)
    from sqlalchemy import select,inspect,update
    with engine.begin() as c:
        versions=c.execute(select(t['schema_versions'].c.version).with_for_update()).scalars().all()
        if versions in ([3],[4],[5],[6]):return
        if versions!=[2]:raise ValueError('unsupported_schema_version')
        later={'capture_audio','asr_tasks','asr_attempts'}
        if set(inspect(c).get_table_names(schema=schema))-later!=set(t)-later:raise ValueError('incomplete_schema')
        if c.execute(text(f'SELECT 1 FROM "{schema}".jobs WHERE state = :state LIMIT 1'),{'state':'running'}).first():
            raise ValueError('stop_and_resolve_running_jobs_before_migration')
        c.execute(text(f'''ALTER TABLE "{schema}".jobs
            ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            ADD COLUMN lease_token UUID,
            ADD COLUMN lease_until TIMESTAMPTZ,
            ADD COLUMN available_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ADD COLUMN extractor_hash VARCHAR(64),
            ADD COLUMN error_code VARCHAR(64)'''))
        next(i for i in t['jobs'].indexes if i.name=='jobs_available').create(c)
        c.execute(update(t['schema_versions']).values(version=3))


def upgrade_capture_schema(engine,schema):
    """Explicit v3 -> v4 migration. Stop writers before applying."""
    if engine.dialect.name!='postgresql':raise ValueError('postgresql_required')
    from sqlalchemy import select,update
    _,t=tables(schema)
    with engine.begin() as c:
        versions=c.execute(select(t['schema_versions'].c.version).with_for_update()).scalars().all()
        if versions in ([4],[5],[6]):return
        if versions!=[3]:raise ValueError('unsupported_schema_version')
        t['capture_audio'].create(c,checkfirst=True)
        c.execute(update(t['schema_versions']).values(version=4))


def upgrade_asr_schema(engine,schema):
    """Stop all old ASR consumers first. Legacy unresolved calls conservatively become unknown."""
    if engine.dialect.name!='postgresql':raise ValueError('postgresql_required')
    from sqlalchemy import select,update,func
    _,t=tables(schema)
    with engine.begin() as c:
        versions=c.execute(select(t['schema_versions'].c.version).with_for_update()).scalars().all()
        if versions in ([5],[6]):return
        if versions!=[4]:raise ValueError('unsupported_schema_version')
        t['asr_tasks'].create(c);t['asr_attempts'].create(c)
        r,a,f,d=t['recordings'],t['capture_audio'],t['recording_finals'],t['drafts']
        rows=c.execute(select(r.c.id,r.c.draft_id).join(a,a.c.recording_id==r.c.id)
            .join(d,d.c.id==r.c.draft_id).where(r.c.expires_at>func.clock_timestamp(),
                a.c.expires_at>func.clock_timestamp(),d.c.expires_at>func.clock_timestamp(),d.c.deleted.is_(False),
                ~select(f.c.recording_id).where(f.c.recording_id==r.c.id).exists())).all()
        for row in rows:
            c.execute(t['asr_tasks'].insert().values(recording_id=row.id,draft_id=row.draft_id,
                state='unknown',error_code='legacy_asr_outcome_unknown'))
        c.execute(update(t['schema_versions']).values(version=5))


def upgrade_context_schema(engine,schema):
    """v5 -> v6: old nonempty contexts lack authorization and cannot be redispatched."""
    from sqlalchemy import select,update,inspect
    _,t=tables(schema)
    with engine.begin() as c:
        versions=c.execute(select(t['schema_versions'].c.version).with_for_update()).scalars().all()
        if versions==[6]:return
        if versions!=[5]:raise ValueError('unsupported_schema_version')
        if 'context_authorization' not in {col['name'] for col in inspect(c).get_columns('asr_tasks',schema=schema)}:
            c.execute(text(f'ALTER TABLE "{schema}".asr_tasks ADD COLUMN context_authorization jsonb'))
        c.execute(update(t['schema_versions']).values(version=6))
