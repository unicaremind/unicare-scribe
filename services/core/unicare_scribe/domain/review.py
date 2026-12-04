"""Explicit pure review/exclusion actions; no implicit confirmation or input grant."""
from ..contracts import parse
from .facts import require, build_coverage, index_sources, resolve_evidence
from .review_events import append_fact_event, validate_events
from ..rendering import render
from ..rendering.policy import check_binding
from ..qc.f1 import run_qc


def _start(snapshot, request, definition, policy, active_input):
    snapshot=parse('facts','Snapshot',snapshot)
    request=parse('requests',definition,request)
    check_binding(snapshot,policy)
    require(not active_input,'input_active')
    require(request['base_revision']==snapshot['revision'],'stale_revision')
    require(not any(e['event_id']==request['request_id'] for e in validate_events(snapshot)), 'duplicate_review_event')
    snapshot['revision']+=1
    return snapshot,request


def _finish(snapshot,policy):
    snapshot['source_coverage']=build_coverage(snapshot['draft_id'],snapshot['sources'],snapshot['facts'],validate_events(snapshot))
    rendered=render(snapshot['facts'],policy=policy)
    snapshot.update(body=rendered['body'],body_hash=rendered['body_hash'])
    snapshot=parse('facts','Snapshot',snapshot)
    return dict(snapshot=snapshot,qc=run_qc(snapshot,policy=policy),
                fact_spans=rendered['fact_spans'],invalidate_confirmations=True)


def review_facts(snapshot, request, *, actor_id, policy=None, active_input=False):
    """actor_id must come from authentication, never the request body.

    Explicit fact selection acknowledges the exact current content, even if it
    was edited; does not remove source/coverage/template BLOCK findings.
    """
    snapshot,request=_start(snapshot,request,'ReviewFacts',policy,active_input)
    ids=set(request['fact_ids']);facts={f['fact_id']:f for f in snapshot['facts']}
    require(ids <= set(facts),'unknown_fact')
    selected=[facts[fid] for fid in request['fact_ids']]
    for fact in selected:fact['review_status']='reviewed'
    append_fact_event(snapshot,actor_id,request['request_id'],'review_facts',selected)
    return _finish(snapshot,policy)


def exclude_source(snapshot, request, *, actor_id, policy=None, active_input=False):
    """Only an unassigned span can be explicitly excluded, with an audit reason."""
    snapshot,request=_start(snapshot,request,'ExcludeSource',policy,active_input)
    resolve_evidence(snapshot['draft_id'],request['evidence'],index_sources(snapshot['sources']))
    event=parse('facts','ReviewEvent',dict(event_id=request['request_id'],actor_id=actor_id,
        draft_id=snapshot['draft_id'],revision=snapshot['revision'],kind='exclude_source',fact_reviews=[],
        evidence=request['evidence'],reason=request['reason']))
    snapshot['review_events']=[*snapshot.get('review_events',[]),event]
    return _finish(snapshot,policy)


def assign_source(snapshot, request, *, actor_id, policy=None, active_input=False):
    """Explicit doctor classification/review of one untouched source span.

    Text and identity are server-owned; no generated facts or blanket exclusions.
    """
    from uuid import uuid4
    snapshot,request=_start(snapshot,request,'AssignSource',policy,active_input)
    reference=request['evidence']
    kind,quote=resolve_evidence(snapshot['draft_id'],reference,index_sources(snapshot['sources']))
    coverage=build_coverage(snapshot['draft_id'],snapshot['sources'],snapshot['facts'],validate_events(snapshot))
    require(any(c['status']=='unassigned' and c['evidence']==reference for c in coverage),'source_span_changed')
    key=request['field_key']
    repeated=key.startswith(('diagnosis.','plan.medications.','plan.tests','plan.procedures'))
    item=str(uuid4()) if repeated else None
    require(not any(f['field_key']==key and f['item_id']==item for f in snapshot['facts']),'duplicate_fact_slot')
    fact=parse('facts','Fact',dict(fact_id=str(uuid4()),field_key=key,item_id=item,
        value=dict(kind='text',text=quote),source='transcribed' if kind=='audio' else 'pasted',
        evidence=[reference],review_status='reviewed',
        **{k:request[k] for k in ('polarity','certainty','temporal_context')}))
    snapshot['facts'].append(fact)
    snapshot['field_states'].append(dict(field_key=key,item_id=item,
        state='explicitly_denied' if fact['polarity']=='denied' else 'present',fact_ids=[fact['fact_id']]))
    append_fact_event(snapshot,actor_id,request['request_id'],'review_facts',[fact])
    return _finish(snapshot,policy)


def add_facts(snapshot, request, *, actor_id, policy=None, active_input=False):
    """Doctor-authored additions; new identities and provenance are server-owned.

    Null item_id allocates a new repeated item. A medication attribute must name
    an existing medication item; arbitrary or cross-draft item IDs are rejected.
    Add a medication name first, then attach its attributes using the returned ID.
    """
    from uuid import uuid4
    snapshot,request=_start(snapshot,request,'AddFacts',policy,active_input)
    added=[]
    for value in request['facts']:
        key=value['field_key'];item=value['item_id']
        repeated=key.startswith(('diagnosis.','plan.medications.','plan.tests','plan.procedures'))
        if key.startswith('plan.medications.') and key!='plan.medications.name':
            require(item is not None and any(f['field_key']=='plan.medications.name' and f['item_id']==item
                    for f in snapshot['facts']), 'medication_name_missing')
        else:
            require(item is None, 'invalid_new_item_identity')
            if repeated:item=str(uuid4())
        require(not any(f['field_key']==key and f['item_id']==item for f in snapshot['facts']), 'duplicate_fact_slot')
        fact=parse('facts','Fact',dict(value,fact_id=str(uuid4()),item_id=item,source='doctor_edited',
            evidence=[],review_status='reviewed',edit_event_id=request['request_id']))
        snapshot['facts'].append(fact);added.append(fact)
        snapshot['field_states'].append(dict(field_key=key,item_id=item,
            state='explicitly_denied' if fact['polarity']=='denied' else 'present',fact_ids=[fact['fact_id']]))
    append_fact_event(snapshot,actor_id,request['request_id'],'edit_facts',added)
    return _finish(snapshot,policy)


def revise_source(snapshot,request,*,actor_id,policy=None,active_input=False):
    """Apply selected unassigned spans to one fact with a doctor-authored full value."""
    from .review_events import fingerprint
    from .facts import source_revision_evidence
    snapshot,request=_start(snapshot,request,'ReviseSource',policy,active_input)
    references=source_revision_evidence(request)
    sources=index_sources(snapshot['sources'])
    coverage=build_coverage(snapshot['draft_id'],snapshot['sources'],snapshot['facts'],validate_events(snapshot))
    for reference in references:
        resolve_evidence(snapshot['draft_id'],reference,sources)
        require(any(c['status']=='unassigned' and c['evidence']==reference for c in coverage),'source_span_changed')
    fact=next((f for f in snapshot['facts'] if f['fact_id']==request['fact_id']),None)
    require(fact is not None,'unknown_fact')
    require(not fact['field_key'].startswith('plan.medications.') and fact['value']['kind']=='text','source_revision_target_unsupported')
    fact.update({k:request[k] for k in ('value','polarity','certainty','temporal_context')})
    fact.update(source='doctor_edited',review_status='reviewed',edit_event_id=request['request_id'])
    extra={'template_hash':snapshot['template_hash']} if 'template_hash' in snapshot else {}
    extra.update({key:request[key] for key in ('evidence','evidences') if key in request})
    event=parse('facts','ReviewEvent',dict(event_id=request['request_id'],actor_id=actor_id,draft_id=snapshot['draft_id'],
        revision=snapshot['revision'],kind='revise_source',
        fact_reviews=[dict(fact_id=fact['fact_id'],fingerprint=fingerprint(fact))],**extra))
    snapshot['review_events']=[*snapshot.get('review_events',[]),event]
    snapshot['field_states']=[dict(field_key=f['field_key'],item_id=f['item_id'],
        state='explicitly_denied' if f['polarity']=='denied' else 'present',fact_ids=[f['fact_id']]) for f in snapshot['facts']]
    return _finish(snapshot,policy)


def undo_source_revision(snapshot,request,*,before,revised,actor_id,policy=None,active_input=False):
    """Restore only an unchanged target, using scoped server-owned history.

    The doctor explicitly reviews the restored value. Source disposition is
    reopened by an append-only undo event, never by erasing the original event.
    """
    from copy import deepcopy
    from .review_events import fingerprint
    from .facts import revoked_source_revision_ids,source_revision_evidence
    snapshot,request=_start(snapshot,request,'UndoSourceRevision',policy,active_input)
    before=parse('facts','Snapshot',before);revised=parse('facts','Snapshot',revised)
    require(before['draft_id']==revised['draft_id']==snapshot['draft_id'],'undo_binding_mismatch')
    require(before['revision']+1==revised['revision']<=request['base_revision'],'undo_revision_mismatch')
    for key in ('template_hash','visit_type','expires_at'):
        require(before.get(key)==revised.get(key)==snapshot.get(key),'undo_binding_mismatch')
    event=next((e for e in validate_events(revised) if e['event_id']==request['revise_request_id']),None)
    require(event is not None and event['kind']=='revise_source' and event['revision']==revised['revision'],
            'undo_binding_mismatch')
    require(revised.get('review_events',[])==[*before.get('review_events',[]),event], 'undo_binding_mismatch')
    events=validate_events(snapshot)
    require(event in events,'undo_binding_mismatch')
    require(event['event_id'] not in revoked_source_revision_ids(snapshot['draft_id'],events),'undo_already_applied')
    fid=event['fact_reviews'][0]['fact_id']
    old=next((f for f in before['facts'] if f['fact_id']==fid),None)
    changed=next((f for f in revised['facts'] if f['fact_id']==fid),None)
    current=next((f for f in snapshot['facts'] if f['fact_id']==fid),None)
    require(old is not None and changed is not None,'undo_binding_mismatch')
    require(old['field_key']==changed['field_key'] and old['item_id']==changed['item_id']
            and old['evidence']==changed['evidence'] and old['value']['kind']=='text'
            and not old['field_key'].startswith('plan.medications.'),'undo_binding_mismatch')
    require([f for f in before['facts'] if f['fact_id']!=fid]==[f for f in revised['facts'] if f['fact_id']!=fid]
            and before['sources']==revised['sources'],'undo_binding_mismatch')
    require(changed.get('edit_event_id')==event['event_id'] and fingerprint(changed)==event['fact_reviews'][0]['fingerprint'],
            'undo_binding_mismatch')
    require(current is not None and fingerprint(current)==fingerprint(changed),'undo_target_changed')
    original=index_sources(before['sources']);sources=index_sources(snapshot['sources'])
    references=source_revision_evidence(event)
    for ref in [*old['evidence'],*references]:
        require(resolve_evidence(snapshot['draft_id'],ref,sources)==resolve_evidence(before['draft_id'],ref,original),
                'undo_source_changed')
    coverage=build_coverage(snapshot['draft_id'],snapshot['sources'],snapshot['facts'],events)
    for ref in references:
        require(any(c['evidence']==ref and c['status']=='doctor_revised'
                    and c['doctor_event_id']==event['event_id'] and c['fact_ids']==[fid] for c in coverage),'undo_source_changed')
    restored=deepcopy(old)
    restored.update(source='doctor_edited',review_status='reviewed',edit_event_id=request['request_id'])
    snapshot['facts']=[restored if f['fact_id']==fid else f for f in snapshot['facts']]
    extra={'template_hash':snapshot['template_hash']} if 'template_hash' in snapshot else {}
    undo=parse('facts','ReviewEvent',dict(event_id=request['request_id'],actor_id=actor_id,draft_id=snapshot['draft_id'],
        revision=snapshot['revision'],kind='undo_source_revision',target_event_id=event['event_id'],
        fact_reviews=[dict(fact_id=fid,fingerprint=fingerprint(restored))],**extra))
    snapshot['review_events']=[*events,undo]
    snapshot['field_states']=[dict(field_key=f['field_key'],item_id=f['item_id'],
        state='explicitly_denied' if f['polarity']=='denied' else 'present',fact_ids=[f['fact_id']]) for f in snapshot['facts']]
    return _finish(snapshot,policy)
