"""F1 mandatory mechanical QC. Includes template applicability and explicit review-event checks."""
from copy import deepcopy
from uuid import uuid4
from ..contracts import parse
from ..domain.facts import build_coverage, index_sources, resolve_evidence, require
from ..rendering import render
from ..rendering.policy import GROUPS, check_binding
from ..domain.review_events import reviewed_fact_ids, validate_events

REQUIRED_RULES = ('f1.source@1', 'f1.coverage@1', 'f1.render@1', 'f1.review@1')


def _source(snapshot):
    index = index_sources(snapshot['sources'])
    for fact in snapshot['facts']:
        for ev in fact['evidence']:
            kind, _ = resolve_evidence(snapshot['draft_id'], ev, index)
            if fact['source'] != 'doctor_edited':
                require(fact['source'] == ('transcribed' if kind == 'audio' else 'pasted'), 'source_kind_mismatch')
        # Edited facts require authenticated event verification by the application.
        # For provider facts keep the exact-evidence guarantee after initial acceptance.
        if fact['source'] != 'doctor_edited':
            require(fact['value']['kind'] == 'text' and len(fact['evidence']) == 1, 'non_verbatim_fact')
            _, quote = resolve_evidence(snapshot['draft_id'], fact['evidence'][0], index)
            require(fact['value']['text'] == quote, 'non_verbatim_fact')
    facts = {f['fact_id']: f for f in snapshot['facts']}
    require(len(facts) == len(snapshot['facts']), 'duplicate_fact_id')
    seen_states = set(); referenced = set()
    for state in snapshot['field_states']:
        key = (state['field_key'], state['item_id'])
        require(key not in seen_states, 'duplicate_field_state'); seen_states.add(key)
        for fid in state['fact_ids']:
            require(fid in facts, 'unknown_state_fact')
            f = facts[fid]
            require((f['field_key'],f['item_id']) == key, 'state_identity_mismatch')
            if state['state'] == 'explicitly_denied':
                require(f['polarity'] == 'denied', 'denial_state_mismatch')
            referenced.add(fid)
    require(referenced == set(facts), 'missing_fact_state')
    require(all(s['expires_at'] == snapshot['expires_at'] for s in snapshot['sources']), 'source_ttl_mismatch')
    return []


def _coverage(snapshot):
    events = validate_events(snapshot)
    expected = build_coverage(snapshot['draft_id'], snapshot['sources'], snapshot['facts'], events)
    # Exclusions require scoped server-side doctor event records.
    require(snapshot['source_coverage'] == expected, 'coverage_mismatch')
    return [('BLOCK', [], 'source_unassigned', [])] if any(c['status'] == 'unassigned' for c in expected) else []


def _render(snapshot, policy=None):
    check_binding(snapshot, policy)
    if not snapshot['facts']:
        return [('BLOCK', [], 'draft_empty', [])]
    expected = render(snapshot['facts'], policy=policy)
    require(expected['body'] == snapshot['body'] and expected['body_hash'] == snapshot['body_hash'], 'body_mismatch')
    require({x['fact_id'] for x in expected['fact_spans']} == {f['fact_id'] for f in snapshot['facts']}, 'render_omission')
    return []


def _review(snapshot):
    verified = reviewed_fact_ids(snapshot)
    pending = [f['fact_id'] for f in snapshot['facts']
               if f['review_status'] != 'reviewed' or f['fact_id'] not in verified]
    return [('WARN', pending, 'facts_unreviewed', [])] if pending else []


def _template(snapshot, policy):
    check_binding(snapshot, policy)
    require(policy is not None, 'template_required')
    facts = snapshot['facts']; present = set(); outcomes = []
    policies = dict(policy.source_policies)
    for fact in facts:
        value = fact['value']
        text = value['text'] if value['kind'] == 'text' else value['decimal'] + ' ' + value['unit']
        if text.strip():
            present.add(fact['field_key'])
        # Allergy is a canonical F1 field absent from the legacy template map.
        allowed = policies.get(fact['field_key'], ('transcribed','pasted','doctor_edited') if fact['field_key']=='allergy' else ())
        if fact['source'] not in allowed:
            outcomes.append(('BLOCK', [fact['fact_id']], 'template_source_not_allowed', [fact['field_key']]))
    for group in policy.required_groups:
        if not present.intersection(group):
            outcomes.append(('BLOCK', [], 'template_required_missing', list(group)))
    for key, limit in policy.max_chars:
        total = sum(len(f['value'].get('text', f['value'].get('decimal','') + f['value'].get('unit','')))
                    for f in facts if f['field_key'] in GROUPS[key])
        if total > limit:
            outcomes.append(('BLOCK', [f['fact_id'] for f in facts if f['field_key'] in GROUPS[key]], 'template_max_chars', list(GROUPS[key])))
    return outcomes


_RULES = dict(zip(REQUIRED_RULES, (_source, _coverage, _render, _review)))
_RULES['f1.template@1'] = _template


def run_qc(snapshot, *, qc_run_id=None, policy=None):
    """All required rules always run. Errors fail closed and never leak input text."""
    snapshot = parse('facts', 'Snapshot', snapshot)
    findings = []; executed = []; status = 'completed'
    required = (*REQUIRED_RULES, 'f1.template@1') if policy is not None or 'template_hash' in snapshot else REQUIRED_RULES
    for rule_id in required:
        try:
            if rule_id in ('f1.render@1','f1.template@1'):
                outcomes = _RULES[rule_id](deepcopy(snapshot), policy=policy)
            else:
                outcomes = _RULES[rule_id](deepcopy(snapshot))
            executed.append(rule_id)
            for outcome in outcomes:
                severity, ids = outcome[:2]
                detail = dict(code=outcome[2], field_keys=outcome[3]) if len(outcome) == 4 else {}
                findings.append(dict(finding_id=str(uuid4()),rule_id=rule_id,severity=severity,
                                     fact_ids=ids,status='open',**detail))
        except Exception:
            status = 'failed'
            findings.append(dict(finding_id=str(uuid4()),rule_id=rule_id,severity='BLOCK',fact_ids=[],status='open',code='qc_rule_failed'))
    extra = {'template_hash':snapshot['template_hash']} if 'template_hash' in snapshot else {}
    return parse('output','QCRun',dict(qc_run_id=qc_run_id or str(uuid4()),draft_id=snapshot['draft_id'],
        revision=snapshot['revision'],body_hash=snapshot['body_hash'],release_bundle_id=snapshot['release_bundle_id'],
        required_rules=list(required),executed_rules=executed,status=status,findings=findings,**extra))


def mechanical_checks_passed(run, *, policy=None):
    """Not confirmation authorization: template, actor, expiry and DB checks remain."""
    run = parse('output','QCRun',run)
    expected = (*REQUIRED_RULES, 'f1.template@1') if policy is not None else REQUIRED_RULES
    binding = run.get('template_hash') == (policy.template_hash if policy else None)
    return (binding and run['status'] == 'completed' and set(run['required_rules']) == set(expected)
            and set(expected) <= set(run['executed_rules'])
            and not any(f['status'] == 'open' and f['severity'] in ('BLOCK','WARN') for f in run['findings']))
