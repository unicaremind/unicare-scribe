import copy
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from unicare_scribe.application.external_qc import snapshot_binding,bind_result,working_copy_hash
from unicare_scribe.contracts import ContractError,parse


class TestAdvisoryBinding(TestCase):
    def setUp(self):
        self.snapshot=dict(draft_id=str(uuid4()),revision=2,body_hash='b'*64,template_hash='a'*64,expires_at='2099-01-01T00:00:00Z')
        self.binding=snapshot_binding(self.snapshot)

    def test_server_binding_overrides_provider_identity_and_advisory_claims(self):
        provider=dict(revision=999,draft_id=str(uuid4()),body_hash='c'*64,template_hash='c'*64,
            expires_at='2200-01-01T00:00:00Z',freshness='stale',current_revision=999,advisory_only=False,findings=['finding'])
        saved=copy.deepcopy(provider)
        result=bind_result(provider,self.binding,dict(snapshot=self.snapshot))
        for key in self.binding:self.assertEqual(result[key],self.binding[key])
        self.assertEqual((result['freshness'],result['current_revision'],result['advisory_only']),('current',2,True))
        self.assertEqual(provider,saved);self.assertEqual(result['findings'],['finding'])

    def test_same_body_new_revision_is_stale_and_other_binding_changes_are_stale(self):
        for key,value in [('revision',3),('body_hash','c'*64),('template_hash','c'*64),
                          ('draft_id',str(uuid4())),('expires_at','2099-01-02T00:00:00Z')]:
            latest={**self.snapshot,key:value}
            with self.subTest(key=key):
                result=bind_result({'freshness':'current'},self.binding,dict(snapshot=latest))
                self.assertEqual(result['freshness'],'stale');self.assertEqual(result['revision'],2)
                self.assertEqual(result['current_revision'],latest['revision'])

    def test_missing_live_snapshot_never_makes_a_report_current(self):
        result=bind_result({},self.binding,dict(revision=1))
        self.assertEqual(result['freshness'],'stale');self.assertEqual(result['revision'],2)

    def test_working_copy_hash_changes_with_text_target_or_base_and_is_order_independent(self):
        payload=dict(base_revision=2,field_key='chief_complaint',fact_id=str(uuid4()),text='咳嗽三天')
        original=working_copy_hash(payload)
        self.assertEqual(original,working_copy_hash(dict(reversed(list(payload.items())))))
        for key,value in [('text','咳嗽五天'),('fact_id',str(uuid4())),('field_key','present_illness'),('base_revision',3)]:
            with self.subTest(key=key):self.assertNotEqual(original,working_copy_hash({**payload,key:value}))
        result=bind_result({},self.binding,dict(snapshot=self.snapshot),working_copy=payload)
        self.assertEqual(result['working_copy_hash'],original)
        self.assertNotIn('text',result)

    def test_binding_contract_rejects_invalid_or_extra_metadata(self):
        metadata=bind_result({},self.binding,dict(snapshot=self.snapshot))
        for delta in ({'advisory_only':False},{'freshness':'completed'},{'current_revision':0},{'working_copy_hash':'bad'},{'text':'clinical'}):
            with self.subTest(delta=delta),self.assertRaises(ContractError):
                parse('output','AdvisoryResultBinding',{**metadata,**delta})
