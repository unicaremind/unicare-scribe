"""用药安全核对 via unicare-studio medical-http-server (`POST /api/v1/medication-check`).

Advisory only, like 内涵质控: findings never edit the draft and never block review or confirmation. Only the
draft's allergy texts (with polarity) and medication names are sent — no identity, no other narrative.
Results are not stored; they describe the submitted revision. HTTP rechecks live access and marks them
current/stale against a fresh snapshot read after the provider returns. The studio rules are deterministic
and report `reviewed=false` while they are seed rules awaiting pharmacist sign-off; that flag is passed on
so the UI can say so.
"""
import json
import logging
from ...application.errors import ApplicationError

logger = logging.getLogger(__name__)

ALLERGY = 'allergy'
MED_NAME = 'plan.medications.name'
SEVERITIES = {'block', 'warn'}
CODES = {'allergy_conflict', 'allergy_cross_caution', 'duplicate_drug', 'duplicate_class'}


def request_from(snapshot):
    """The minimal check input and a map back from names/texts to the facts the doctor can open."""
    allergies, meds, by_drug, by_allergy = [], [], {}, {}
    for f in snapshot.get('facts') or []:
        v = f.get('value') or {}
        if v.get('kind') != 'text':
            continue
        if f['field_key'] not in (ALLERGY, MED_NAME):
            continue
        text = (v.get('text') or '').strip()
        if len(text) > 200:
            raise ApplicationError('medcheck_input_too_long', 422)
        if not text:
            continue
        if f['field_key'] == ALLERGY:
            polarity = f.get('polarity') if f.get('polarity') in ('affirmed', 'denied') else 'unspecified'
            allergies.append({'text': text, 'polarity': polarity})
            by_allergy[text] = None if text in by_allergy else f['fact_id']
        elif f['field_key'] == MED_NAME:
            meds.append({'name': text})
            by_drug[text] = (None, None) if text in by_drug else (f['fact_id'], f.get('item_id'))
    if len(allergies) > 64 or len(meds) > 64:
        raise ApplicationError('medcheck_input_too_long', 422)
    return {'allergies': allergies, 'medications': meds}, by_drug, by_allergy


class MedicationCheck:
    def __init__(self, base_url, service_key, *, timeout=10, transport=None):
        if not base_url.startswith(('http://', 'https://')) or not service_key or len(service_key) < 24:
            raise ValueError('invalid_medication_check_configuration')
        self.base = base_url.rstrip('/'); self.key = service_key; self.timeout = timeout
        self.transport = transport or self._post

    def _post(self, payload):
        import httpx
        headers = {'X-Service-Key': self.key, 'Accept-Encoding': 'identity'}
        with httpx.Client(timeout=self.timeout, follow_redirects=False, trust_env=False) as client:
            with client.stream('POST', self.base + '/api/v1/medication-check', json=payload, headers=headers) as r:
                content = bytearray()
                for chunk in r.iter_raw():
                    if len(content) + len(chunk) > 500_000:
                        return 502, None
                    content.extend(chunk)
                status = r.status_code
        try:
            return status, json.loads(content)
        except (ValueError, UnicodeError):
            return status, None

    def check(self, snapshot):
        payload, by_drug, by_allergy = request_from(snapshot)
        base = {'revision': snapshot['revision'], 'findings': [], 'checked': bool(payload['medications']),
                'discarded_findings_count': 0, 'normalization_complete': True}
        if not payload['medications']:
            return dict(base, ruleset_version=None, reviewed=None)
        try:
            status, body = self.transport(payload)
        except Exception as exc:
            logger.warning('medcheck_request_failed error=%s', type(exc).__name__)
            raise ApplicationError('medcheck_unavailable', 503) from None
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get('findings'), list):
            raise ApplicationError('medcheck_unavailable', 503)
        if (len(body['findings']) > 64
                or ('reviewed' in body and type(body['reviewed']) is not bool)
                or ('rulesetVersion' in body and (not isinstance(body['rulesetVersion'], str)
                    or not 0 < len(body['rulesetVersion']) <= 64))):
            raise ApplicationError('medcheck_unavailable', 503)
        findings = []
        for f in body['findings']:
            if (not isinstance(f, dict) or not isinstance(f.get('code'), str) or f['code'] not in CODES
                    or not isinstance(f.get('severity'), str) or f['severity'] not in SEVERITIES
                    or not isinstance(f.get('drug'), str) or f['drug'] not in by_drug
                    or not isinstance(f.get('message', ''), str) or len(f.get('message', '')) > 300
                    or any(f.get(k) is not None and (not isinstance(f[k], str) or len(f[k]) > 200)
                           for k in ('related', 'classLabel'))):
                base['discarded_findings_count'] += 1
                base['normalization_complete'] = False
                continue
            drug = f['drug']
            fact_id, item_id = by_drug.get(drug, (None, None))
            related = f.get('related')
            findings.append({'code': f['code'], 'severity': f['severity'], 'message': str(f.get('message') or '')[:300],
                             'drug': drug, 'related': related if isinstance(related, str) else None,
                             'class_label': f.get('classLabel') if isinstance(f.get('classLabel'), str) else None,
                             'fact_id': fact_id, 'item_id': item_id,
                             'allergy_fact_id': by_allergy.get(related) if isinstance(related, str) else None})
        findings.sort(key=lambda x: (x['severity'] != 'block', x['code']))
        return dict(base, ruleset_version=str(body.get('rulesetVersion') or '')[:64], reviewed=body.get('reviewed') is True,
                    findings=findings)
