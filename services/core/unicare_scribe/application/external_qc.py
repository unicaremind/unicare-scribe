"""Server-owned advisory report bindings; no execution or confirmation authorization."""
from hashlib import sha256
import json
from ..contracts import parse


SNAPSHOT_KEYS=('draft_id','revision','body_hash','template_hash','expires_at')


def snapshot_binding(snapshot):
    return parse('output','QCSnapshotBinding',{key:snapshot[key] for key in SNAPSHOT_KEYS})


def working_copy_hash(payload):
    """Bind unsaved field text too; the saved body's hash cannot distinguish keystrokes."""
    value={key:payload.get(key) for key in ('base_revision','field_key','fact_id','text')}
    return sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def bind_result(result,binding,current,*,working_copy=None):
    """current must be a newly authorized live read AFTER the provider returns.

    Freshness describes that read, not later client edits. Provider metadata never
    replaces the server-owned snapshot identity, expiry or advisory boundary.
    """
    binding=parse('output','QCSnapshotBinding',binding)
    latest=current.get('snapshot')
    fresh=latest is not None and all(latest.get(key)==binding[key] for key in SNAPSHOT_KEYS)
    metadata=dict(binding,freshness='current' if fresh else 'stale',
                  current_revision=latest['revision'] if latest is not None else current['revision'],advisory_only=True)
    if working_copy is not None:metadata['working_copy_hash']=working_copy_hash(working_copy)
    return dict(result,**parse('output','AdvisoryResultBinding',metadata))
