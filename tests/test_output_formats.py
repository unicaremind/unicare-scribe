"""医院输出格式: layout only — headings, separators, merging; fact text verbatim, binding checked."""
import copy
import json
from pathlib import Path
from uuid import uuid4
from unittest import TestCase
import _bootstrap
from unicare_scribe.domain.facts import FactError
from unicare_scribe.rendering.policy import compile_policy
from unicare_scribe.rendering.formats import compile_format, load_formats
from unicare_scribe.rendering import render, render_his, prepare_output
from unicare_scribe.template import resolve

ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'templates/base/outpatient_note.western_medicine'


class TestOutputFormats(TestCase):
    def setUp(self):
        self.policy=compile_policy(resolve(BASE))
        snap=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        facts=snap['facts'];dx=next(f for f in facts if f['field_key']=='diagnosis.name')
        def clone(key,value,item):
            f=copy.deepcopy(dx);f.update(fact_id=str(uuid4()),field_key=key,value=value,item_id=item);return f
        med=str(uuid4())
        self.facts=facts+[clone('diagnosis.name',{'kind':'text','text':'支气管炎待排'},str(uuid4())),
            clone('plan.medications.name',{'kind':'text','text':'阿莫西林胶囊'},med),
            clone('plan.medications.dose',{'kind':'quantity','decimal':'0.5','unit':'g'},med),
            clone('plan.medications.frequency',{'kind':'text','text':'每日三次'},med)]
        self.texts=['咳嗽三天','咽红','考虑上呼吸道感染','支气管炎待排','阿莫西林胶囊','0.5 g','每日三次','多喝水']

    def test_default_format_matches_body(self):
        body=render(self.facts,policy=self.policy)['body']
        fmt=compile_format('plain@1',{})
        self.assertEqual(render_his(self.facts,field_keys=None,policy=self.policy,fmt=fmt).replace('用药：药名：阿莫西林胶囊','处置·药名：阿莫西林胶囊').replace('；剂量：','；处置·剂量：').replace('；频次：','；处置·频次：'),body)

    def test_hospital_layout_merges_numbers_and_keeps_every_fact_verbatim(self):
        fmt=compile_format('hosp-a-mz@1',{'name':'某院门诊','heading':'bracket','section_gap':1,'merge':True,'numbering':True,
            'medication':'compact','labels':{'physical_exam':'体格检查','plan':'处理','medications':'处理'}})
        out=render_his(self.facts,field_keys=None,policy=self.policy,fmt=fmt)
        self.assertEqual(out,'【主诉】咳嗽三天\n\n【现病史】咳嗽三天\n\n【体格检查】咽红\n\n【诊断】1.考虑上呼吸道感染；2.支气管炎待排\n\n【处理】1.多喝水；2.阿莫西林胶囊 0.5 g 每日三次')
        for t in self.texts:self.assertIn(t,out)

    def test_invalid_formats_are_rejected(self):
        for fid,spec in [('Bad@1',{}),('ok@1',{'heading':'{label}'}),('ok@1',{'numbering':True}),('ok@1',{'labels':{'allergy':'过敏：'}}),
                         ('ok@1',{'labels':{'diagnosis':'x'*13}}),('ok@1',{'join':'\n'}),('ok@1',{'extra':1}),('ok@1',{'labels':{'visit_date':'日期'}})]:
            with self.assertRaises(FactError,msg=str(spec)):compile_format(fid,spec)

    def test_prepare_binds_format_to_device_version(self):
        from test_f1_review import TestF1Review
        h=TestF1Review('test_bound_prepared_output_uses_template_labels');h.setUp()
        snap=h.review(h.start()['snapshot'])['snapshot']
        fmt=compile_format('hosp-a@2',{'heading':'bracket'})
        req=dict(request_id=str(uuid4()),revision=snap['revision'],device_id=str(uuid4()),field_keys=['chief_complaint','plan.advice'])
        kw=dict(prepared_output_id=str(uuid4()),host_profile='plain_lines',expires_at='2026-09-12T00:05:00Z',policy=h.base)
        out=prepare_output(snap,req,host_profile_version='his:hosp-a@2',output_format=fmt,**kw)
        self.assertEqual(out['final_utf8'],'【主诉】咳嗽三天\n【处置·建议】多喝水');self.assertEqual(out['host_profile_version'],'his:hosp-a@2')
        self.assertEqual(prepare_output(snap,req,host_profile_version='his:hosp-a@2',output_format=fmt,**kw),out,'deterministic (confirm re-renders)')
        with self.assertRaisesRegex(FactError,'output_format_mismatch'):
            prepare_output(snap,req,host_profile_version='clipboard-1',output_format=fmt,**kw)

    def test_load_formats_file(self):
        import tempfile,os
        with tempfile.NamedTemporaryFile('w',suffix='.json',delete=False,encoding='utf-8') as f:
            json.dump({'formats':{'hosp-a@1':{'heading':'bracket'}},'workspaces':{'11111111-1111-4111-8111-111111111111':'hosp-a@1'}},f)
        try:
            formats,ws=load_formats(f.name)
            self.assertEqual(list(formats),['his:hosp-a@1']);self.assertEqual(ws['11111111-1111-4111-8111-111111111111'],'his:hosp-a@1')
            with open(f.name,'w') as g:json.dump({'formats':{},'workspaces':{'x':'missing@1'}},g)
            with self.assertRaises(FactError):load_formats(f.name)
        finally:os.unlink(f.name)
