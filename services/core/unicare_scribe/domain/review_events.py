"""Review evidence records. Authentication belongs to the application boundary."""
import json
from hashlib import sha256
from ..contracts import parse
from .facts import require, revoked_source_revision_ids


def fingerprint(fact):
    payload={k:v for k,v in fact.items() if k!='review_status'}
    return sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def validate_events(snapshot):
    events=snapshot.get('review_events',[]);ids=set()
    for raw in events:
        e=parse('facts','ReviewEvent',raw)
        require(e['event_id'] not in ids, 'duplicate_review_event');ids.add(e['event_id'])
        require(e['draft_id']==snapshot['draft_id'] and e['revision']<=snapshot['revision'], 'invalid_review_event_binding')
    revoked_source_revision_ids(snapshot['draft_id'],events)
    return events


def reviewed_fact_ids(snapshot):
    events=validate_events(snapshot)
    revoked=revoked_source_revision_ids(snapshot['draft_id'],events)
    facts={f['fact_id']:f for f in snapshot['facts']};reviewed=set()
    for event in events:
        if event['event_id'] in revoked:continue
        if event['kind'] not in ('review_facts','edit_facts','revise_source','undo_source_revision'):continue
        if event.get('template_hash') != snapshot.get('template_hash'):continue
        for entry in event['fact_reviews']:
            f=facts.get(entry['fact_id'])
            if f is not None and entry['fingerprint']==fingerprint(f):
                reviewed.add(f['fact_id'])
    return reviewed


def append_fact_event(snapshot, actor_id, event_id, kind, facts):
    existing=validate_events(snapshot)
    require(not any(e['event_id']==event_id for e in existing), 'duplicate_review_event')
    extra = {'template_hash':snapshot['template_hash']} if 'template_hash' in snapshot else {}
    event=parse('facts','ReviewEvent',dict(event_id=event_id,actor_id=actor_id,draft_id=snapshot['draft_id'],
        revision=snapshot['revision'],kind=kind,fact_reviews=[dict(fact_id=f['fact_id'],fingerprint=fingerprint(f)) for f in facts], **extra))
    snapshot['review_events']=[*existing,event]
