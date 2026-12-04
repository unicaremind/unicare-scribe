"""Per-doctor habit memory (个人习惯记忆): recognition hotwords and correction pairs.

What this optional adapter currently keeps (retention does not establish suitability):
- Terms: text of facts the doctor REVIEWED in name-like fields only (diagnosis, drug, test, procedure names).
  Field and length filters do not prove absence of patient information. See docs design review D07.
- Corrections: when the doctor edits an ASR-transcribed fact in a name-like or exam field, the short
  differing spans (e.g. 阿莫西林 ← 阿模西林). Only pairs seen in >=2 different drafts are ever offered back.
- Nothing here edits a draft. Terms bias ASR (context prompt); corrections are shown as one-tap suggestions.
- The doctor can switch it off (stops learning and use) or delete it; rows not observed for 180 days are excluded from use and purged on maintenance reads/writes.
Stored in its own PostgreSQL schema "<core schema>_memory" so the versioned Core schema is untouched.

常用语 (phrases) are different: text the doctor explicitly saves (e.g. 心肺听诊未及异常) to insert with one tap.
They are never learned from drafts, are kept until the doctor deletes them, and keep working when learning is
switched off. Insertion only changes the open editor; the doctor still saves.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID as _UUID, uuid4
import difflib
import re

from sqlalchemy import (Boolean, Column, DateTime, Integer, BigInteger, MetaData, String, Table, and_, case, delete, func, inspect, select, text)
from sqlalchemy.dialects.postgresql import UUID, insert

from ..application.errors import ApplicationError

TERM_FIELDS = frozenset({'diagnosis.name', 'plan.medications.name', 'plan.tests', 'plan.procedures'})
CORRECTION_FIELDS = TERM_FIELDS | {'plan.medications.dose', 'plan.medications.route', 'plan.medications.frequency',
                                   'allergy', 'auxiliary', 'physical_exam', 'past_history'}
TERM_RE = re.compile(r'[一-龥A-Za-z0-9·\-+./%()（）]{2,20}')
SPAN_RE = re.compile(r'[一-龥A-Za-z0-9·\-+./%()（）]{1,12}')
RETENTION = timedelta(days=180)
MAX_CONTEXT_TERMS = 80
MIN_CORRECTION_DRAFTS = 2
MAX_PHRASES = 100
MAX_PHRASE_CHARS = 200
# Free-text fields a phrase may be offered for (quantity and code-like fields excluded).
PHRASE_FIELDS = frozenset({'chief_complaint', 'present_illness', 'past_history', 'allergy', 'physical_exam', 'auxiliary',
                           'diagnosis.name', 'plan.tests', 'plan.procedures', 'plan.advice', 'plan.follow_up',
                           'smoking_history'})


def clean_term(value):
    t = ''.join(str(value or '').split())
    return t if TERM_RE.fullmatch(t) and not t.isdigit() else None


def correction_pairs(before, after, limit=3):
    """Short replaced spans between the ASR text and the doctor's edit. Insertions/deletions are ignored:
    they are content changes, not recognition errors."""
    a, b = str(before or ''), str(after or '')
    if not a or not b or a == b:
        return []
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != 'replace':
            continue
        if any(ch.isdigit() for ch in a[i1:i2] + b[j1:j2]):
            continue  # changed numbers are clinical edits (dose, days), never recognition habits
        # Widen 1-char spans with shared context (模→莫 becomes 阿模→阿莫) so a suggestion is specific enough
        # to show without firing on every text that happens to contain one character.
        while (i2 - i1 < 2 or j2 - j1 < 2) and (i1 > 0 and j1 > 0 or i2 < len(a) and j2 < len(b)):
            if i1 > 0 and j1 > 0:
                i1 -= 1; j1 -= 1
            else:
                i2 += 1; j2 += 1
        x, y = a[i1:i2].strip(), b[j1:j2].strip()
        if len(x) < 2 or len(y) < 2:
            continue
        if SPAN_RE.fullmatch(x or '') and SPAN_RE.fullmatch(y or '') and x != y:
            out.append((x, y))
        if len(out) >= limit:
            break
    return out


class DoctorMemory:
    def __init__(self, engine, core_schema, *, clock=None):
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,54}', core_schema):
            raise ValueError('invalid_database_schema')
        self.engine = engine; self.schema = core_schema + '_memory'; self.clock = clock
        m = MetaData(schema=self.schema)
        self.prefs = Table('prefs', m, Column('workspace_id', UUID(as_uuid=False), primary_key=True),
            Column('doctor_id', UUID(as_uuid=False), primary_key=True), Column('enabled', Boolean, nullable=False),
            Column('context_epoch', BigInteger, nullable=False, server_default='0'),
            Column('updated_at', DateTime(timezone=True), nullable=False, server_default=text('CURRENT_TIMESTAMP')))
        self.items = Table('items', m, Column('workspace_id', UUID(as_uuid=False), primary_key=True),
            Column('doctor_id', UUID(as_uuid=False), primary_key=True), Column('kind', String(16), primary_key=True),
            Column('term', String(40), primary_key=True), Column('source', String(40), primary_key=True),
            Column('drafts', Integer, nullable=False), Column('last_draft', UUID(as_uuid=False), nullable=False),
            Column('last_seen', DateTime(timezone=True), nullable=False, server_default=text('CURRENT_TIMESTAMP')))
        self.phrases = Table('phrases', m, Column('id', UUID(as_uuid=False), primary_key=True),
            Column('workspace_id', UUID(as_uuid=False), nullable=False), Column('doctor_id', UUID(as_uuid=False), nullable=False),
            Column('field_key', String(40), nullable=True), Column('text', String(MAX_PHRASE_CHARS), nullable=False),
            Column('uses', Integer, nullable=False, server_default=text('0')),
            Column('last_used', DateTime(timezone=True), nullable=False, server_default=text('CURRENT_TIMESTAMP')))
        self.versions = Table('schema_versions', m, Column('version', Integer, primary_key=True))
        self.metadata = m

    def _schema_lock(self, c):
        c.execute(text('SELECT pg_advisory_xact_lock(hashtext(:k))'), {'k': self.schema + ':schema'})

    def _validate_schema(self, c, *, legacy=False, v1=False):
        inspector = inspect(c)
        expected = [self.prefs, self.items, self.phrases] + ([] if legacy else [self.versions])
        if set(inspector.get_table_names(schema=self.schema)) != {t.name for t in expected}:
            raise ValueError('incompatible_memory_schema')
        for table in expected:
            columns = inspector.get_columns(table.name, schema=self.schema)
            actual = {col['name']: (str(col['type'].compile(dialect=c.dialect)), col['nullable']) for col in columns}
            wanted = {col.name: (str(col.type.compile(dialect=c.dialect)), col.nullable) for col in table.columns}
            if (legacy or v1) and table is self.prefs:wanted.pop('context_epoch')
            primary = inspector.get_pk_constraint(table.name, schema=self.schema)['constrained_columns']
            if actual != wanted or set(primary) != {col.name for col in table.primary_key}:
                raise ValueError('incompatible_memory_schema')

    def initialize(self):
        """Create a fresh schema, or validate v2. Never adopt legacy tables implicitly."""
        with self.engine.begin() as c:
            self._schema_lock(c)
            c.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"'))
            existing = inspect(c).get_table_names(schema=self.schema)
            if existing:
                if 'schema_versions' not in existing:
                    raise ValueError('memory_migration_required')
                self._validate_schema(c)
                if c.execute(select(self.versions.c.version)).scalars().all() != [2]:
                    raise ValueError('unsupported_memory_schema_version')
                return
            self.metadata.create_all(c)
            c.execute(self.versions.insert().values(version=2))

    def migrate_legacy(self):
        """Explicit legacy/v1 -> v2 migration. Stop old memory consumers first."""
        with self.engine.begin() as c:
            self._schema_lock(c)
            existing = inspect(c).get_table_names(schema=self.schema)
            if 'schema_versions' in existing:
                versions=c.execute(select(self.versions.c.version)).scalars().all()
                if versions==[2]:
                    self._validate_schema(c);return
                if versions!=[1]:raise ValueError('unsupported_memory_schema_version')
                self._validate_schema(c,v1=True)
            else:
                self._validate_schema(c,legacy=True)
                self.versions.create(c)
                c.execute(self.versions.insert().values(version=1))
            c.execute(text(f'ALTER TABLE "{self.schema}".prefs ADD COLUMN context_epoch bigint NOT NULL DEFAULT 0'))
            c.execute(self.versions.update().values(version=2))

    def _now(self, c):
        return self.clock() if self.clock else c.execute(select(func.clock_timestamp())).scalar_one()

    def _owner(self, actor):
        return and_(self.items.c.workspace_id == actor.workspace_id, self.items.c.doctor_id == actor.doctor_id)

    # --- preferences & doctor control ---
    def _lock(self, c, actor):
        # Works even before a preference row exists. No external calls under this lock.
        c.execute(text('SELECT pg_advisory_xact_lock(hashtext(:k))'),
                  {'k': self.schema + ':memory:' + actor.workspace_id + ':' + actor.doctor_id})

    def _enabled(self, c, actor):
        value = c.execute(select(self.prefs.c.enabled).where(self.prefs.c.workspace_id == actor.workspace_id,
                                                             self.prefs.c.doctor_id == actor.doctor_id)).scalar()
        return True if value is None else bool(value)

    def enabled(self, actor):
        with self.engine.begin() as c:
            self._lock(c, actor)
            return self._enabled(c, actor)

    def set_enabled(self, actor, enabled):
        if type(enabled) is not bool:
            raise ApplicationError('invalid_contract', 422)
        with self.engine.begin() as c:
            self._lock(c, actor)
            stmt = insert(self.prefs).values(workspace_id=actor.workspace_id, doctor_id=actor.doctor_id, enabled=enabled, context_epoch=1)
            c.execute(stmt.on_conflict_do_update(index_elements=['workspace_id', 'doctor_id'],
                                                 set_={'enabled': enabled, 'context_epoch': self.prefs.c.context_epoch+1, 'updated_at': func.clock_timestamp()}))
        return self.view(actor)

    def view(self, actor):
        with self.engine.begin() as c:
            self._lock(c, actor)
            enabled = self._enabled(c, actor)
            self._purge(c, actor)
            rows = list(c.execute(select(self.items.c.kind, self.items.c.term, self.items.c.source, self.items.c.drafts)
                .where(self._owner(actor)).order_by(self.items.c.drafts.desc(), self.items.c.term)).mappings())
        return {'enabled': enabled,
                'terms': [{'term': r['term'], 'drafts': r['drafts']} for r in rows if r['kind'] == 'term'][:200],
                'corrections': [{'from': r['source'], 'to': r['term'], 'drafts': r['drafts'],
                                 'active': r['drafts'] >= MIN_CORRECTION_DRAFTS} for r in rows if r['kind'] == 'correction'][:200]}

    def forget(self, actor, payload):
        if payload == {'all': True}:
            where = self._owner(actor)
        else:
            if set(payload) - {'kind', 'term', 'from'} or payload.get('kind') not in ('term', 'correction') or not isinstance(payload.get('term'), str):
                raise ApplicationError('invalid_contract', 422)
            source = payload.get('from', '') if payload['kind'] == 'correction' else ''
            if not isinstance(source, str):
                raise ApplicationError('invalid_contract', 422)
            where = and_(self._owner(actor), self.items.c.kind == payload['kind'], self.items.c.term == payload['term'],
                         self.items.c.source == source)
        with self.engine.begin() as c:
            self._lock(c, actor)
            pref=insert(self.prefs).values(workspace_id=actor.workspace_id,doctor_id=actor.doctor_id,enabled=True,context_epoch=1)
            c.execute(pref.on_conflict_do_update(index_elements=['workspace_id','doctor_id'],
                set_={'context_epoch':self.prefs.c.context_epoch+1,'updated_at':func.clock_timestamp()}))
            c.execute(delete(self.items).where(where))
        return self.view(actor)

    def _purge(self, c, actor):
        c.execute(delete(self.items).where(self._owner(actor), self.items.c.last_seen <= self._now(c) - RETENTION))

    # --- learning (best effort, after the clinical write has committed) ---
    def _bump(self, c, actor, draft_id, kind, term, source=''):
        now = self._now(c)
        stmt = insert(self.items).values(workspace_id=actor.workspace_id, doctor_id=actor.doctor_id, kind=kind, term=term,
                                         source=source, drafts=1, last_draft=draft_id, last_seen=now)
        # A term counts once per draft: repeated reviews of the same draft do not inflate it.
        c.execute(stmt.on_conflict_do_update(index_elements=['workspace_id', 'doctor_id', 'kind', 'term', 'source'],
            set_={'drafts': case((self.items.c.last_seen <= now - RETENTION, 1),
                                else_=self.items.c.drafts + (stmt.excluded.last_draft != self.items.c.last_draft).cast(Integer)),
                  'last_draft': stmt.excluded.last_draft, 'last_seen': now}))

    def learn(self, actor, draft_id, operation, payload, before, after):
        """Called with the pre- and post-change snapshots of a successful doctor operation."""
        learned = 0
        with self.engine.begin() as c:
            self._lock(c, actor)
            if not self._enabled(c, actor):
                return 0
            if operation == 'review' and after:
                ids = set(payload.get('fact_ids') or [])
                for f in after.get('facts') or []:
                    if f['fact_id'] in ids and f['field_key'] in TERM_FIELDS and f['value'].get('kind') == 'text':
                        term = clean_term(f['value']['text'])
                        if term:
                            self._bump(c, actor, draft_id, 'term', term); learned += 1
            elif operation in ('edit', 'edit-medication') and before:
                old = {f['fact_id']: f for f in before.get('facts') or []}
                pairs = []
                if operation == 'edit':
                    for e in payload.get('edits') or []:
                        f = old.get(e.get('fact_id')); rep = (e.get('replacement') or {}).get('value') or {}
                        if f and f.get('source') == 'transcribed' and f['field_key'] in CORRECTION_FIELDS and f['value'].get('kind') == 'text' and rep.get('kind') == 'text':
                            found = correction_pairs(f['value']['text'], rep.get('text'))
                            pairs += found
                            term = clean_term(rep.get('text')) if found and f['field_key'] in TERM_FIELDS else None
                            if term:  # the doctor's corrected spelling of a name is itself a hotword
                                self._bump(c, actor, draft_id, 'term', term); learned += 1
                else:
                    group = {f['field_key']: f for f in old.values() if f.get('item_id') == payload.get('item_id')}
                    for field in payload.get('fields') or []:
                        f = group.get(field.get('field_key')); v = field.get('value') or {}
                        if f and f.get('source') == 'transcribed' and f['value'].get('kind') == 'text' and v.get('kind') == 'text':
                            found = correction_pairs(f['value']['text'], v.get('text'))
                            pairs += found
                            term = clean_term(v.get('text')) if found and f['field_key'] in TERM_FIELDS else None
                            if term:
                                self._bump(c, actor, draft_id, 'term', term); learned += 1
                for wrong, right in pairs[:6]:
                    self._bump(c, actor, draft_id, 'correction', right, wrong); learned += 1
            self._purge(c, actor)
        return learned

    # --- use ---
    def context_snapshot(self,c,actor):
        """Caller owns the transaction; authorization lock lasts through ASR dispatch commit."""
        self._lock(c,actor)
        if not self._enabled(c,actor):return None,None
        now=self._now(c)
        epoch=c.execute(select(self.prefs.c.context_epoch).where(self.prefs.c.workspace_id==actor.workspace_id,
            self.prefs.c.doctor_id==actor.doctor_id)).scalar() or 0
        rows=c.execute(select(self.items.c.term,self.items.c.last_seen).where(self._owner(actor),
            self.items.c.last_seen>now-RETENTION,
            (self.items.c.kind=='term')|((self.items.c.kind=='correction')&(self.items.c.drafts>=MIN_CORRECTION_DRAFTS)))
            .order_by(self.items.c.drafts.desc(),self.items.c.last_seen.desc()).limit(MAX_CONTEXT_TERMS*2)).all()
        terms=[];deadlines=[]
        for term,last_seen in rows:
            if term not in terms:terms.append(term);deadlines.append(last_seen+RETENTION)
            if len(terms)>=MAX_CONTEXT_TERMS:break
        if not terms:return None,None
        context=('以下是本医生常用的医学术语，识别时如听到请优先使用这些写法：'+'、'.join(terms))[:600]
        return context,dict(origin='doctor_memory',epoch=epoch,expires_at=min(deadlines).isoformat())

    def authorize_context(self,c,actor,authorization):
        self._lock(c,actor)
        if not self._enabled(c,actor):return False
        epoch=c.execute(select(self.prefs.c.context_epoch).where(self.prefs.c.workspace_id==actor.workspace_id,
            self.prefs.c.doctor_id==actor.doctor_id)).scalar() or 0
        return (authorization.get('epoch')==epoch and
                datetime.fromisoformat(authorization['expires_at'])>self._now(c))

    def asr_context(self, workspace_id, doctor_id):
        from ..ports.identity import ActorContext
        actor=ActorContext(workspace_id,doctor_id,frozenset())
        with self.engine.begin() as c:
            context,_=self.context_snapshot(c,actor)
            return context

    # --- 常用语: explicit, doctor-authored ---
    def _phrase_owner(self, actor):
        p = self.phrases.c
        return and_(p.workspace_id == actor.workspace_id, p.doctor_id == actor.doctor_id)

    def list_phrases(self, actor):
        p = self.phrases.c
        with self.engine.connect() as c:
            rows = c.execute(select(p.id, p.field_key, p.text, p.uses).where(self._phrase_owner(actor))
                             .order_by(p.uses.desc(), p.last_used.desc(), p.id)).mappings().all()
        return {'phrases': [{'id': r['id'], 'field_key': r['field_key'], 'text': r['text'], 'uses': r['uses']} for r in rows]}

    def add_phrase(self, actor, payload):
        if not isinstance(payload, dict) or set(payload) - {'text', 'field_key'} or 'text' not in payload:
            raise ApplicationError('invalid_contract', 422)
        value = payload['text']; field = payload.get('field_key')
        if not isinstance(value, str) or (field is not None and field not in PHRASE_FIELDS):
            raise ApplicationError('invalid_contract', 422)
        value = ' '.join(''.join(ch for ch in value if ch.isprintable() or ch == '\n').split())
        if not value or len(value) > MAX_PHRASE_CHARS:
            raise ApplicationError('invalid_phrase', 422)
        p = self.phrases.c
        with self.engine.begin() as c:
            # Serialize per doctor so the cap and de-duplication hold under concurrent saves.
            c.execute(text('SELECT pg_advisory_xact_lock(hashtext(:k))'), {'k': 'phrases:' + actor.workspace_id + ':' + actor.doctor_id})
            same = c.execute(select(p.id).where(self._phrase_owner(actor), p.text == value,
                             p.field_key.is_(None) if field is None else p.field_key == field)).first()
            if same is None:
                count = c.execute(select(func.count()).select_from(self.phrases).where(self._phrase_owner(actor))).scalar_one()
                if count >= MAX_PHRASES:
                    raise ApplicationError('too_many_phrases', 409)
                c.execute(self.phrases.insert().values(id=str(uuid4()), workspace_id=actor.workspace_id,
                          doctor_id=actor.doctor_id, field_key=field, text=value, uses=0))
        return self.list_phrases(actor)

    def _phrase_id(self, value):
        try:
            return str(_UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ApplicationError('not_found', 404) from None

    def delete_phrase(self, actor, phrase_id):
        with self.engine.begin() as c:
            c.execute(delete(self.phrases).where(self._phrase_owner(actor), self.phrases.c.id == self._phrase_id(phrase_id)))
        return self.list_phrases(actor)

    def use_phrase(self, actor, phrase_id):
        """Ordering only: most used first. Never records where or in which draft it was used."""
        p = self.phrases.c
        with self.engine.begin() as c:
            done = c.execute(self.phrases.update().where(self._phrase_owner(actor), p.id == self._phrase_id(phrase_id))
                             .values(uses=p.uses + 1, last_used=func.clock_timestamp())).rowcount
        if not done:
            raise ApplicationError('not_found', 404)
        return {'status': 'recorded'}
