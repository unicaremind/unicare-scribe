import copy
import json
from pathlib import Path
from unittest import TestCase
import _bootstrap
from unicare_scribe.adapters.extraction.compatible import CompatibleExtractor
from unicare_scribe.ports.extraction import ExtractionError

ROOT=Path(__file__).resolve().parents[1]


class TestExtraction(TestCase):
    def setUp(self):
        self.s=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        self.batch=dict(base_revision=1,candidates=[])
        self.response=dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(self.batch)))])
        self.calls=[]
        def transport(payload):self.calls.append(payload);return self.response
        self.extractor=CompatibleExtractor(endpoint='https://model.example.invalid/v1',model='test',transport=transport)

    def extract(self):
        return self.extractor.extract(draft_id=self.s['draft_id'],base_revision=1,source=self.s['sources'][0])

    def test_exactly_one_call_and_scoped_source(self):
        self.assertEqual(self.extract(),self.batch)
        self.assertEqual(len(self.calls),1)
        body=self.calls[0]
        self.assertEqual(body['model'],'test')
        source=json.loads(body['messages'][1]['content'])
        self.assertEqual(source['source'],self.s['sources'][0])
        self.assertNotIn('actor_id',source)

    def test_incomplete_response_is_not_a_draft(self):
        for reason in ('length','content_filter',None):
            self.response['choices'][0]['finish_reason']=reason
            with self.subTest(reason=reason),self.assertRaisesRegex(ExtractionError,'model_output_incomplete'):self.extract()

    def test_refusal_and_forged_metadata_rejected(self):
        self.response['choices'][0]['message']['refusal']='no'
        with self.assertRaisesRegex(ExtractionError,'model_output_rejected'):self.extract()
        self.response['choices'][0]['message']=dict(content=json.dumps(dict(self.batch,actor_id='forged')))
        with self.assertRaisesRegex(ExtractionError,'invalid_model_response'):self.extract()

    def test_wrong_revision_rejected(self):
        self.response['choices'][0]['message']['content']=json.dumps(dict(self.batch,base_revision=2))
        with self.assertRaisesRegex(ExtractionError,'model_revision_mismatch'):self.extract()

    def test_malformed_response_does_not_echo_content(self):
        self.response['choices'][0]['message']['content']='SYNTHETIC_SECRET_PATIENT'
        with self.assertRaisesRegex(ExtractionError,'^invalid_model_response$'):self.extract()

    def test_remote_plaintext_credentials_and_redirect_like_url_rejected(self):
        for url in ('http://remote.example/v1','https://user:secret@example.com/v1','https://example.com/v1?key=secret','file:///tmp/model'):
            with self.subTest(url=url),self.assertRaises(ExtractionError):CompatibleExtractor(endpoint=url,model='test')

    def test_fingerprint_pins_model_and_endpoint_not_secret(self):
        a=CompatibleExtractor(endpoint='http://127.0.0.1/v1',model='a',api_key='one')
        b=CompatibleExtractor(endpoint='http://127.0.0.1/v1',model='a',api_key='two')
        c=CompatibleExtractor(endpoint='http://127.0.0.1/v1',model='b')
        self.assertEqual(a.fingerprint,b.fingerprint);self.assertNotEqual(a.fingerprint,c.fingerprint)

    def test_oversized_source_never_calls_model(self):
        self.s['sources'][0]['segments']=[dict(segment_id=str(i),text='x'*20000) for i in range(4)]
        with self.assertRaisesRegex(ExtractionError,'source_too_large'):self.extract()
        self.assertEqual(self.calls,[])

    def test_http_transport_rejects_errors_without_reading_echoed_body(self):
        import httpx
        from unittest.mock import patch
        original=httpx.Client
        captured=[]
        def handler(request):
            captured.append(request)
            return httpx.Response(429,json={'error':{'message':'SYNTHETIC_SECRET_PATIENT','code':'SYNTHETIC_SECRET_PATIENT'}})
        def client(**kwargs):return original(transport=httpx.MockTransport(handler),**kwargs)
        extractor=CompatibleExtractor(endpoint='https://model.example.invalid/v1',model='test',api_key='test-only-key')
        with patch('httpx.Client',side_effect=client):
            with self.assertRaisesRegex(ExtractionError,'^model_unavailable$') as ctx:
                extractor.extract(draft_id=self.s['draft_id'],base_revision=1,source=self.s['sources'][0])
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(len(captured),1)
        self.assertEqual(captured[0].headers['Authorization'],'Bearer test-only-key')

    def test_http_transport_body_timeout_and_size_are_bounded(self):
        import httpx
        from unittest.mock import patch
        original=httpx.Client
        class TimeoutBody(httpx.SyncByteStream):
            def __iter__(self):raise httpx.ReadTimeout('SYNTHETIC_SECRET_PATIENT');yield b''
        class HugeBody(httpx.SyncByteStream):
            def __iter__(self):yield b'x'*1048577
        for stream,code in ((TimeoutBody(),'model_timeout'),(HugeBody(),'model_response_too_large')):
            def client(**kwargs):
                return original(transport=httpx.MockTransport(lambda req:httpx.Response(200,stream=stream)),**kwargs)
            extractor=CompatibleExtractor(endpoint='https://model.example.invalid/v1',model='test')
            with self.subTest(code=code),patch('httpx.Client',side_effect=client):
                with self.assertRaisesRegex(ExtractionError,'^'+code+'$'):
                    extractor.extract(draft_id=self.s['draft_id'],base_revision=1,source=self.s['sources'][0])

    def test_http_transport_will_not_follow_redirect(self):
        import httpx
        from unittest.mock import patch
        original=httpx.Client;calls=[]
        def handler(request):
            calls.append(request)
            return httpx.Response(307,headers={'location':'https://other.example.invalid/collect'})
        def client(**kwargs):return original(transport=httpx.MockTransport(handler),**kwargs)
        extractor=CompatibleExtractor(endpoint='https://model.example.invalid/v1',model='test')
        with patch('httpx.Client',side_effect=client),self.assertRaisesRegex(ExtractionError,'model_request_rejected'):
            extractor.extract(draft_id=self.s['draft_id'],base_revision=1,source=self.s['sources'][0])
        self.assertEqual(len(calls),1)

    def test_http_transport_reads_complete_json_response(self):
        import httpx
        from unittest.mock import patch
        original=httpx.Client;body=json.dumps(self.response).encode()
        class Body(httpx.SyncByteStream):
            def __iter__(self):yield body[:20];yield body[20:]
        def client(**kwargs):
            return original(transport=httpx.MockTransport(lambda req:httpx.Response(200,stream=Body())),**kwargs)
        extractor=CompatibleExtractor(endpoint='https://model.example.invalid/v1',model='test')
        with patch('httpx.Client',side_effect=client):
            result=extractor.extract(draft_id=self.s['draft_id'],base_revision=1,source=self.s['sources'][0])
        self.assertEqual(result,self.batch)

    def test_single_json_fence_accepted_but_extra_prose_rejected(self):
        self.response['choices'][0]['message']['content']='```json\n'+json.dumps(self.batch)+'\n```'
        self.assertEqual(self.extract(),self.batch)
        self.response['choices'][0]['message']['content']='Here is the result:\n```json\n'+json.dumps(self.batch)+'\n```'
        with self.assertRaisesRegex(ExtractionError,'^invalid_model_response$'):
            self.extract()
