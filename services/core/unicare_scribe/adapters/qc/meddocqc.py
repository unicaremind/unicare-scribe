"""Connotation QC (病历内涵质控) through the meddocqc service.

Boundaries:
- Server-side only. meddocqc authenticates with one shared service key and has no doctor identity, so the
  key lives here and every call is made on behalf of an already-authenticated doctor for a draft that doctor
  can read. Clients never see the key or talk to meddocqc.
- Advisory only. Findings never edit facts, never gate review or confirmation; the doctor decides.
- No clinical text is stored here. The run index keeps (trace_id -> owner, draft, revision) in memory only so
  a later disposition can be checked against its owner and snapshot binding; it is lost on restart (410).
- Input is the current snapshot's own fact text, mapped onto meddocqc's nine outpatient fields.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from uuid import UUID

logger = logging.getLogger(__name__)

from ...application.errors import ApplicationError
from ...application.external_qc import snapshot_binding

NINE = ('主诉','现病史','既往史','个人病史','家族病史','体格检查','辅助检查信息','处理意见','诊断名称')
# Frozen F1 field_key -> (meddocqc field, prefix inside that field). Prefixes keep the source readable when
# several keys share one field; they are grammatical labels, not clinical content.
FIELD_MAP = {
    'chief_complaint':('主诉',''),'present_illness':('现病史',''),
    'past_history':('既往史',''),'allergy':('既往史','过敏史：'),
    'smoking_history':('个人病史','吸烟史：'),
    'temperature':('体格检查','体温 '),'blood_pressure':('体格检查','血压 '),'physical_exam':('体格检查',''),
    'auxiliary':('辅助检查信息',''),'diagnosis.name':('诊断名称',''),
    'plan.tests':('处理意见','检查：'),'plan.procedures':('处理意见','处置：'),
    'plan.advice':('处理意见',''),'plan.follow_up':('处理意见','随访：'),
}
MEDICATION_KEYS = ('plan.medications.name','plan.medications.dose','plan.medications.route',
                   'plan.medications.frequency','plan.medications.duration')
DECISIONS = frozenset({'accepted','overridden'})
REASONS = frozenset({'confirmed','false_positive','not_applicable','insufficient_evidence'})
RUN_TTL = 7200
MAX_RUNS = 5000


def _text(value):
    return value['text'] if value.get('kind') == 'text' else f"{value.get('decimal','')} {value.get('unit','')}".strip()


def nine_fields(snapshot):
    """Map snapshot facts to meddocqc fields. Returns (fields, pieces) where pieces locate each fact's text
    inside its field so a finding's quote can be traced back to a fact_id."""
    parts = {k: [] for k in NINE}
    facts = snapshot.get('facts') or []
    for f in facts:
        key = f['field_key']
        if key in FIELD_MAP:
            field, prefix = FIELD_MAP[key]
            parts[field].append((prefix, _text(f['value']), f['fact_id']))
    # One line per medication item, attributes in fixed order, drug name first.
    items = {}
    for f in facts:
        if f['field_key'] in MEDICATION_KEYS and f.get('item_id'):
            items.setdefault(f['item_id'], {})[f['field_key']] = f
    for group in items.values():
        name = group.get('plan.medications.name')
        if name is None:
            continue
        for key in MEDICATION_KEYS:
            if key in group:
                parts['处理意见'].append(('用药：' if key == MEDICATION_KEYS[0] else ' ', _text(group[key]['value']), group[key]['fact_id']))
    fields, pieces = {}, []
    for field in NINE:
        out = ''
        for prefix, text, fact_id in parts[field]:
            if out and not prefix.startswith(' '):
                out += '；'
            out += prefix
            start = len(out); out += text
            pieces.append((field, start, len(out), fact_id))
        fields[field] = out
    return fields, pieces


def locate(field, start, end, pieces):
    # A cross-fact span must never select whichever fact happens to be first.
    matches = [fact_id for f, s, e, fact_id in pieces
               if f == field and s <= start < end <= e]
    return matches[0] if len(matches) == 1 else None


def verified_evidence(evidence, fields):
    """Only relay exact code-point spans in the actual submitted nine fields."""
    if not isinstance(evidence, list):
        return []
    out = []
    for ev in evidence:
        if not isinstance(ev, dict):
            continue
        field, start, end, quote = (ev.get(k) for k in ('field', 'start', 'end', 'quote'))
        if (isinstance(field, str) and field in fields and type(start) is int and type(end) is int
                and 0 <= start < end <= len(fields[field]) and isinstance(quote, str)
                and fields[field][start:end] == quote):
            out.append(ev)
    return out


def validate_report(data, *, incremental=False):
    """Validate consumed structure before normalization or run registration.

    Unknown metadata remains forward compatible. Invalid evidence is handled by
    verified_evidence rather than treated as a verified anchor.
    """
    def fail():
        raise ApplicationError('qc_unavailable', 503)
    def text(value, limit):
        return isinstance(value, str) and 0 < len(value) <= limit
    def findings(value, tier=None):
        if not isinstance(value, list) or len(value) > 1024:
            fail()
        for f in value:
            if not isinstance(f, dict) or not text(f.get('constraint_id'), 256):
                fail()
            if 'tier' in f and f['tier'] != tier:
                fail()
            for key, limit in (('severity', 32), ('defect', 256), ('message', 4000)):
                if key in f and f[key] is not None and not text(f[key], limit):
                    fail()
            suggestion = f.get('suggestion')
            if suggestion is not None:
                if not isinstance(suggestion, dict):
                    fail()
                if 'kind' in suggestion and suggestion['kind'] is not None and not text(suggestion['kind'], 64):
                    fail()
                if 'options' in suggestion and (not isinstance(suggestion['options'], list)
                        or len(suggestion['options']) > 64
                        or any(not isinstance(o, str) for o in suggestion['options'])):
                    fail()
                if 'target_field' in suggestion and suggestion['target_field'] is not None and not isinstance(suggestion['target_field'], str):
                    fail()
    if not isinstance(data, dict):
        fail()
    if incremental:
        findings(data.get('findings'), 'T0')
        return
    if not text(data.get('trace_id'), 256) or not any(k in data for k in ('t0', 't1')):
        fail()
    for key in ('t0', 't1'):
        if key not in data:
            continue
        stage = data[key]
        if not isinstance(stage, dict):
            fail()
        findings(stage.get('findings', []), key.upper())
        for counter in ('constraints_evaluated', 'constraints_skipped_missing_premise'):
            if counter in stage and (type(stage[counter]) is not int or not 0 <= stage[counter] <= 1_000_000):
                fail()
    if 'clinical_status' in data and not text(data['clinical_status'], 64):
        fail()
    if 'limitations' in data and (not isinstance(data['limitations'], list)
            or len(data['limitations']) > 64 or any(not text(v, 1000) for v in data['limitations'])):
        fail()


def _suggestion(f):
    """meddocqc suggestions are spans already in the record or closed enums, never composed prose."""
    s = f.get('suggestion') or {}
    options = [o for o in (s.get('options') or []) if isinstance(o, str) and 0 < len(o) <= 40][:5]
    target = s.get('target_field') if s.get('target_field') in NINE else None
    return {'suggestion': s.get('kind', 'none') or 'none', 'options': options, 'target_field': target}


def field_of(field_key):
    if field_key in FIELD_MAP:
        return FIELD_MAP[field_key][0]
    if field_key in MEDICATION_KEYS:
        return '处理意见'
    return None


class MeddocqcClient:
    def __init__(self, base_url, api_key, *, timeout=15, transport=None):
        if not base_url.startswith(('http://', 'https://')) or not api_key:
            raise ValueError('invalid_qc_configuration')
        self.base = base_url.rstrip('/'); self.key = api_key; self.timeout = timeout
        self.transport = transport or self._post

    def _post(self, path, payload):
        import httpx
        headers = {'Authorization': 'Bearer ' + self.key, 'Accept-Encoding': 'identity'}
        with httpx.Client(timeout=self.timeout, follow_redirects=False, trust_env=False) as client:
            with client.stream('POST', self.base + path, json=payload, headers=headers) as r:
                content = bytearray()
                for chunk in r.iter_raw():
                    if len(content) + len(chunk) > 2_000_000:
                        return 502, None
                    content.extend(chunk)
                status = r.status_code
        try:
            return status, json.loads(content)
        except (ValueError, UnicodeError):
            return status, None

    def post(self, path, payload):
        try:
            return self.transport(path, payload)
        except Exception as exc:
            logger.warning('meddocqc_request_failed path=%s error=%s', path, type(exc).__name__)
            raise ApplicationError('qc_unavailable', 503) from None


class ConnotationQC:
    """Runs meddocqc on a readable snapshot and relays dispositions for runs this process started."""

    def __init__(self, client, *, dept_code='00', clock=time.monotonic):
        self.client = client; self.dept_code = dept_code or '00'; self.clock = clock
        self.runs = {}; self.lock = threading.Lock()

    def _remember(self, trace, owner, draft_id, binding, constraints):
        now = self.clock()
        with self.lock:
            for k in [k for k, v in self.runs.items() if v['until'] < now]:
                del self.runs[k]
            prior=self.runs.get(trace)
            if prior is not None:
                if (prior['owner']!=owner or prior['draft']!=draft_id or prior['binding']!=binding
                        or prior['constraints']!=constraints):
                    raise ApplicationError('qc_trace_conflict',503)
                return  # A repeated trace must not rebind or extend its local retention.
            while len(self.runs) >= MAX_RUNS:
                self.runs.pop(next(iter(self.runs)))
            self.runs[trace] = {'owner': owner, 'draft': draft_id, 'binding': binding,
                                'constraints': constraints, 'until': now + RUN_TTL}

    def check(self, actor, draft_id, snapshot, *, doc_type):
        binding=snapshot_binding(snapshot)
        fields, pieces = nine_fields(snapshot)
        visit = 'emergency' if doc_type == 'emergency_note' else ('initial' if snapshot['visit_type'] == 'first' else 'follow_up')
        status, data = self.client.post('/v1/qc/text', {
            'document_type': 'outpatient', 'encounter_id': draft_id, 'record_version': str(snapshot['revision']),
            'dept_code': self.dept_code, 'visit_type': visit, 'fields': fields})
        if status == 422:
            raise ApplicationError('qc_input_too_long', 422)
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get('trace_id'), str):
            raise ApplicationError('qc_unavailable', 503)
        validate_report(data)
        findings, constraints = [], {}
        for tier_key in ('t0', 't1'):
            result = data.get(tier_key) or {}
            for f in result.get('findings') or []:
                tier = f.get('tier') or tier_key.upper()
                ev = verified_evidence(f.get('evidence'), fields)
                first = ev[0] if ev else None
                constraints[(f.get('constraint_id'), tier)] = True
                findings.append({
                    'constraint_id': f.get('constraint_id'), 'tier': tier, 'severity': f.get('severity'),
                    'defect': f.get('defect'), 'message': f.get('message'),
                    'field': first['field'] if first else None, 'quote': first.get('quote') if first else None,
                    'anchor_status': 'verified' if first else 'unavailable',
                    'fact_id': locate(first['field'], first.get('start', 0), first.get('end', 0), pieces) if first else None,
                    **_suggestion(f),
                })
        order = {'BLOCKING': 0, 'WARNING': 1, 'ADVISORY': 2, 'INFO': 3}
        findings.sort(key=lambda x: order.get(str(x['severity']).upper(), 9))
        self._remember(data['trace_id'], (actor.workspace_id, actor.doctor_id), draft_id, binding, constraints)
        t0, t1 = data.get('t0') or {}, data.get('t1') or {}
        return {'trace_id': data['trace_id'], 'revision': snapshot['revision'], 'findings': findings,
                'constraints_evaluated': int(t0.get('constraints_evaluated') or 0) + int(t1.get('constraints_evaluated') or 0),
                'constraints_skipped': int(t1.get('constraints_skipped_missing_premise') or 0),
                'coverage_counts_reported': ('constraints_evaluated' in t0 and 'constraints_evaluated' in t1
                                             and 'constraints_skipped_missing_premise' in t1),
                'clinical_status': data.get('clinical_status', 'candidate'),
                'limitations': list(data.get('limitations') or []),
                'advisory_only': True}

    def field_check(self, draft_id, snapshot, payload):
        """T0 on the text the doctor is typing, before it is saved. Nothing is stored or edited: the working
        copy only replaces (or adds) one fact in memory to rebuild the nine fields, and only findings for the
        edited field are returned."""
        if set(payload) - {'base_revision', 'field_key', 'text', 'fact_id'} or not {'base_revision', 'field_key', 'text'} <= set(payload):
            raise ApplicationError('invalid_contract', 422)
        text, key, fact_id = payload['text'], payload['field_key'], payload.get('fact_id')
        if (not isinstance(text, str) or len(text) > 2000 or type(payload['base_revision']) is not int
                or not isinstance(key, str) or field_of(key) is None or (fact_id is not None and not isinstance(fact_id, str))):
            raise ApplicationError('invalid_contract', 422)
        if snapshot['revision'] != payload['base_revision']:
            raise ApplicationError('stale_revision', 409)
        facts = [dict(f) for f in snapshot.get('facts') or []]
        target = next((f for f in facts if f['fact_id'] == fact_id), None) if fact_id else None
        if fact_id and (target is None or target['field_key'] != key):
            raise ApplicationError('not_found', 404)
        if target is not None:
            target['value'] = {'kind': 'text', 'text': text}
        else:
            facts.append({'fact_id': 'working', 'field_key': key, 'item_id': None, 'value': {'kind': 'text', 'text': text}})
        fields, _ = nine_fields({**snapshot, 'facts': facts})
        status, data = self.client.post('/v1/qc/incremental', {'fields': fields, 'dept_code': self.dept_code})
        if status != 200 or not isinstance(data, dict):
            raise ApplicationError('qc_unavailable', 503)
        validate_report(data, incremental=True)
        field = field_of(key)
        hints = []
        evidence_unavailable_count = 0
        for f in data.get('findings') or []:
            verified = verified_evidence(f.get('evidence'), fields)
            ev = [e for e in verified if e['field'] == field]
            if not ev:
                raw = f.get('evidence')
                if not verified or (isinstance(raw, list) and any(
                        isinstance(e, dict) and e.get('field') == field for e in raw)):
                    evidence_unavailable_count += 1
                continue
            hints.append({'constraint_id': f.get('constraint_id'), 'severity': f.get('severity'), 'message': f.get('message'),
                          'quote': ev[0].get('quote'), 'anchor_status': 'verified', **_suggestion(f)})
        return {'field': field, 'hints': hints, 'evidence_unavailable_count': evidence_unavailable_count,
                'advisory_only': True}

    def disposition(self, actor, draft_id, payload):
        if set(payload) != {'request_id', 'trace_id', 'constraint_id', 'tier', 'decision', 'reason_code'}:
            raise ApplicationError('invalid_contract', 422)
        try:
            request_id = str(UUID(str(payload['request_id'])))
        except ValueError:
            raise ApplicationError('invalid_contract', 422) from None
        if (payload['tier'] not in ('T0', 'T1') or payload['decision'] not in DECISIONS
                or payload['reason_code'] not in REASONS or not isinstance(payload['constraint_id'], str)
                or not isinstance(payload['trace_id'], str)):
            raise ApplicationError('invalid_contract', 422)
        with self.lock:
            run = self.runs.get(payload['trace_id'])
        if (run is None or run['until'] < self.clock() or run['owner'] != (actor.workspace_id, actor.doctor_id)
                or run['draft'] != draft_id):
            raise ApplicationError('qc_run_expired', 410)
        if (payload['constraint_id'], payload['tier']) not in run['constraints']:
            raise ApplicationError('not_found', 404)
        status, data = self.client.post('/v1/qc/disposition', {
            'disposition_id': request_id, 'trace_id': payload['trace_id'], 'constraint_id': payload['constraint_id'],
            'tier': payload['tier'], 'decision': payload['decision'], 'reason_code': payload['reason_code']})
        if status == 409:
            raise ApplicationError('idempotency_conflict', 409)
        if status == 404:
            raise ApplicationError('qc_run_expired', 410)
        if status != 200:
            raise ApplicationError('qc_unavailable', 503)
        return {'status': 'recorded', 'decision': payload['decision'], **run['binding']}
