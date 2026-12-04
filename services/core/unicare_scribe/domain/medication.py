"""Atomic doctor-directed edits to one medication object."""
from copy import deepcopy
from uuid import uuid4
from ..contracts import parse
from .facts import require
from .review import _start, _finish
from .review_events import append_fact_event

PREFIX='plan.medications.'
NAME=PREFIX+'name'


def _group(snapshot,item_id):
    group=[f for f in snapshot['facts'] if f['item_id']==item_id and f['field_key'].startswith(PREFIX)]
    require(any(f['field_key']==NAME for f in group),'medication_not_found')
    return group


def _finish_group(snapshot,policy):
    snapshot['field_states']=[dict(field_key=f['field_key'],item_id=f['item_id'],
        state='explicitly_denied' if f['polarity']=='denied' else 'present',fact_ids=[f['fact_id']]) for f in snapshot['facts']]
    return _finish(snapshot,policy)


def create_medication(snapshot,request,*,actor_id,policy=None,active_input=False):
    """Create a complete doctor-authored object with server-owned identities."""
    snapshot,request=_start(snapshot,request,'CreateMedicationGroup',policy,active_input)
    fields=request['fields'];keys=[field['field_key'] for field in fields]
    require(len(set(keys))==len(keys),'duplicate_medication_field')
    require(NAME in keys,'medication_name_missing')
    item_id=str(uuid4());added=[]
    for field in fields:
        added.append(parse('facts','Fact',dict(field,fact_id=str(uuid4()),item_id=item_id,evidence=[],
            source='doctor_edited',review_status='reviewed',edit_event_id=request['request_id'])))
    snapshot['facts'].extend(added)
    append_fact_event(snapshot,actor_id,request['request_id'],'edit_facts',added)
    return _finish_group(snapshot,policy)


def edit_medication(snapshot,request,*,actor_id,policy=None,active_input=False):
    """fields is the explicitly reviewed full desired group, not a partial patch.

    Keep unchanged facts and their review events. Omitted attributes are removed;
    removed evidence becomes unassigned, never silently excluded.
    """
    snapshot,request=_start(snapshot,request,'EditMedicationGroup',policy,active_input)
    group=_group(snapshot,request['item_id']);old={f['field_key']:f for f in group}
    fields=request['fields'];keys=[f['field_key'] for f in fields]
    require(len(set(keys))==len(keys),'duplicate_medication_field')
    require(NAME in keys,'medication_name_missing')
    changed=[];replacement=[]
    for field in fields:
        prior=old.get(field['field_key'])
        if prior is not None and all(prior[k]==v for k,v in field.items()):
            replacement.append(prior);continue
        fact=deepcopy(prior) if prior else dict(fact_id=str(uuid4()),item_id=request['item_id'],evidence=[])
        fact.update(field,source='doctor_edited',review_status='reviewed',edit_event_id=request['request_id'])
        fact=parse('facts','Fact',fact);replacement.append(fact);changed.append(fact)
    ids={f['fact_id'] for f in group};result=[];inserted=False
    for fact in snapshot['facts']:
        if fact['fact_id'] in ids:
            if not inserted:result.extend(replacement);inserted=True
        else:result.append(fact)
    snapshot['facts']=result
    if changed:append_fact_event(snapshot,actor_id,request['request_id'],'edit_facts',changed)
    return _finish_group(snapshot,policy)


def delete_medication(snapshot,request,*,actor_id,policy=None,active_input=False):
    """Resolve the entire object on the server, never trust a client fact ID list."""
    snapshot,request=_start(snapshot,request,'DeleteMedicationGroup',policy,active_input)
    group=_group(snapshot,request['item_id']);ids={f['fact_id'] for f in group}
    snapshot['facts']=[f for f in snapshot['facts'] if f['fact_id'] not in ids]
    return _finish_group(snapshot,policy)


def restore_medication(snapshot,request,*,before,deleted,item_id,policy=None,active_input=False):
    """Historical snapshots must come from the scoped server transaction, never a client.

    Restore only this group. Reuse existing review evidence without granting new
    review credit; changed source coverage or a reappearing object blocks restore.
    """
    from .facts import index_sources,resolve_evidence
    snapshot,request=_start(snapshot,request,'UndoMedicationDelete',policy,active_input)
    before=parse('facts','Snapshot',before);deleted=parse('facts','Snapshot',deleted)
    require(before['draft_id']==deleted['draft_id']==snapshot['draft_id'],'undo_binding_mismatch')
    require(before['revision']+1==deleted['revision']<=request['base_revision'],'undo_revision_mismatch')
    for key in ('template_hash','visit_type','expires_at'):
        require(before.get(key)==deleted.get(key)==snapshot.get(key),'undo_binding_mismatch')
    group=_group(before,item_id);ids={f['fact_id'] for f in group}
    require(not any(f['item_id']==item_id or f['fact_id'] in ids for f in snapshot['facts']),'undo_target_changed')
    require(deleted['facts']==[f for f in before['facts'] if f['fact_id'] not in ids],'undo_binding_mismatch')
    old_sources=index_sources(before['sources']);sources=index_sources(snapshot['sources'])
    def coverage_at(s,ref):
        parts=[]
        for c in s['source_coverage']:
            ev=c['evidence']
            if all(ev[k]==ref[k] for k in ('draft_id','source_id','source_revision','segment_id')):
                start=max(ref['start'],ev['start']);end=min(ref['end'],ev['end'])
                if start<end:parts.append((start,end,c['status'],tuple(c['fact_ids']),c.get('doctor_event_id')))
        return sorted(parts)
    for fact in group:
        for ref in fact['evidence']:
            require(resolve_evidence(snapshot['draft_id'],ref,sources)==resolve_evidence(before['draft_id'],ref,old_sources),'undo_source_changed')
            require(coverage_at(snapshot,ref)==coverage_at(deleted,ref),'undo_source_changed')
    # Retain current work and place the restored object before its next surviving old neighbour.
    original=before['facts'];last=max(i for i,f in enumerate(original) if f['fact_id'] in ids)
    following={f['fact_id'] for f in original[last+1:]}
    at=next((i for i,f in enumerate(snapshot['facts']) if f['fact_id'] in following),len(snapshot['facts']))
    snapshot['facts'][at:at]=deepcopy(group)
    return _finish_group(snapshot,policy)
