import base64
from unittest import TestCase
import _bootstrap
from unicare_scribe.adapters.transcription import CompatibleTranscriber
from unicare_scribe.application.transcription import TranscriptionWorker, segment
from unicare_scribe.application.errors import ApplicationError
from unicare_scribe.adapters.persistence.postgres import digest
from unicare_scribe.contracts import parse
from unicare_scribe.ports.identity import GatewayContext
from unicare_scribe.ports.transcription import TranscriptionError

WS='11111111-1111-4111-8111-111111111111'


def pending(rid='22222222-2222-4222-8222-222222222222'):
    return dict(recording_id=rid,draft_id='33333333-3333-4333-8333-333333333333',source_id='44444444-4444-4444-8444-444444444444',
                base_revision=1,audio_sha256='a'*64,audio_bytes=10,last_chunk_seq=0,workspace_id=WS,content=b'RIFFwav')


class FakeRepo:
    """Worker orchestration fake; PostgreSQL tests verify claims and atomicity."""
    def __init__(self,items,fail=None):
        self.items=list(items);self.finals=[];self.fail_handoff=fail
        self.states={p['recording_id']:'queued' for p in items};self.results={};self.attempts={}
    def claim(self,fingerprint,*,max_attempts):
        for p in self.items:
            state=self.states[p['recording_id']]
            if state in ('queued','result_ready'):
                self.states[p['recording_id']]='result_ready' if state=='result_ready' else 'running'
                return dict(p,state=self.states[p['recording_id']],lease_token='fake')
        return None
    def dispatch(self,claim,context):
        rid=claim['recording_id'];self.attempts[rid]=self.attempts.get(rid,0)+1
        return context
    def save_result(self,claim,payload):
        self.results[claim['recording_id']]=payload;self.states[claim['recording_id']]='result_ready'
    def handoff(self,claim,service_id):
        if self.fail_handoff:raise self.fail_handoff
        self.finals.append((GatewayContext(service_id,claim['workspace_id']),self.results[claim['recording_id']]))
        self.states[claim['recording_id']]='completed'
    def release_result(self,claim):pass
    def fail(self,claim,error,*,max_attempts):
        rid=claim['recording_id'];safe=error.outcome in ('not_dispatched','rejected')
        state='queued' if safe and error.retryable and self.attempts[rid]<max_attempts else 'failed' if safe or error.outcome=='completed' else 'unknown'
        self.states[rid]=state;return state


class FakeASR:
    fingerprint='f'
    def __init__(self,*results):self.results=list(results);self.calls=[]
    def transcribe(self,audio,*,mime):
        self.calls.append((audio,mime));r=self.results.pop(0)
        if isinstance(r,Exception):raise r
        return r


class TestSegment(TestCase):
    def test_partition_keeps_text_verbatim(self):
        text='咳嗽三天，伴发热。咽红！考虑上感；\n多喝水'
        segs=segment(text)
        self.assertEqual(''.join(s['text'] for s in segs),text)
        self.assertEqual([s['segment_id'] for s in segs],['s1','s2','s3','s4','s5'][:len(segs)])
        self.assertEqual(segs[0]['text'],'咳嗽三天，伴发热。')

    def test_caps_segment_count_and_rejects_blank(self):
        segs=segment('好。'*600)
        self.assertLessEqual(len(segs),256);self.assertEqual(''.join(s['text'] for s in segs),'好。'*600)
        with self.assertRaises(TranscriptionError):segment(' \n ')


class TestWorker(TestCase):
    def test_final_is_contract_valid_bound_and_deterministic(self):
        repo=FakeRepo([pending()]);asr=FakeASR('咳嗽三天。咽红。')
        worker=TranscriptionWorker(repo,asr,service_id='core-asr')
        self.assertEqual(worker.run_once(),'completed');self.assertEqual(worker.run_once(),'idle')
        gateway,payload=repo.finals[0]
        self.assertEqual(gateway,GatewayContext('core-asr',WS))
        parse('handoff','Final',payload)
        self.assertEqual(payload['transcript_digest'],digest(payload['segments']))
        for k in ('audio_sha256','audio_bytes','last_chunk_seq','source_id','base_revision'):self.assertEqual(payload[k],pending()[k])
        self.assertEqual(asr.calls,[(b'RIFFwav','audio/wav')])
        again=FakeRepo([pending()]);TranscriptionWorker(again,FakeASR('咳嗽三天。咽红。'),service_id='core-asr').run_once()
        self.assertEqual(again.finals[0][1]['request_id'],payload['request_id'])

    def test_retryable_errors_retry_then_give_up(self):
        repo=FakeRepo([pending()]);err=TranscriptionError('asr_unavailable',True,outcome='rejected')
        worker=TranscriptionWorker(repo,FakeASR(err,err,err),service_id='core-asr',max_attempts=3)
        self.assertEqual([worker.run_once() for _ in range(4)],['queued','queued','failed','idle'])
        self.assertEqual(repo.finals,[])

    def test_unknown_outcome_is_not_retried_after_worker_restart(self):
        repo=FakeRepo([pending()]);asr=FakeASR(TranscriptionError('asr_timeout',True))
        self.assertEqual(TranscriptionWorker(repo,asr,service_id='asr').run_once(),'unknown')
        self.assertEqual(TranscriptionWorker(repo,asr,service_id='asr').run_once(),'idle')
        self.assertEqual(len(asr.calls),1)

    def test_saved_result_handoff_failure_does_not_repeat_provider(self):
        repo=FakeRepo([pending()],fail=RuntimeError('database unavailable'));asr=FakeASR('好。')
        self.assertEqual(TranscriptionWorker(repo,asr,service_id='asr').run_once(),'handoff_pending')
        repo.fail_handoff=None
        self.assertEqual(TranscriptionWorker(repo,asr,service_id='asr').run_once(),'completed')
        self.assertEqual(len(asr.calls),1)

    def test_known_invalid_result_fails_without_retry(self):
        repo=FakeRepo([pending()]);asr=FakeASR(TranscriptionError('empty_transcript',outcome='completed'))
        worker=TranscriptionWorker(repo,asr,service_id='asr')
        self.assertEqual([worker.run_once(),worker.run_once()],['failed','idle'])


class TestCompatibleTranscriber(TestCase):
    def make(self,response):
        self.calls=[]
        def transport(payload):self.calls.append(payload);return response
        return CompatibleTranscriber(endpoint='https://asr.example.invalid/v1',model='qwen3-asr-flash',transport=transport)

    def test_inline_audio_and_verbatim_text(self):
        t=self.make(dict(choices=[dict(finish_reason='stop',message=dict(content='咳嗽三天'))]))
        self.assertEqual(t.transcribe(b'RIFF1234',mime='audio/wav'),'咳嗽三天')
        body=self.calls[0];self.assertEqual(body['asr_options'],{'enable_itn':False});self.assertFalse(body['stream'])
        uri=body['messages'][0]['content'][0]['input_audio']['data']
        self.assertEqual(base64.b64decode(uri.split(',',1)[1]),b'RIFF1234');self.assertTrue(uri.startswith('data:audio/wav;base64,'))

    def test_rejects_bad_config_and_responses(self):
        for endpoint in ('http://asr.example.invalid/v1','https://u:p@asr.example.invalid','ftp://x'):
            with self.assertRaises(TranscriptionError):CompatibleTranscriber(endpoint=endpoint,model='m')
        for response,code in ((dict(choices=[dict(finish_reason='length',message=dict(content='x'))]),'asr_output_incomplete'),
                              (dict(choices=[dict(finish_reason='stop',message=dict(content='  '))]),'empty_transcript'),
                              (dict(choices=[]),'invalid_asr_response'),
                              (dict(choices=[dict(finish_reason='stop',message=dict(content='字'*20001))]),'invalid_asr_response')):
            with self.assertRaises(TranscriptionError) as ctx:self.make(response).transcribe(b'x',mime='audio/wav')
            self.assertEqual(ctx.exception.code,code)
        with self.assertRaises(TranscriptionError):self.make({}).transcribe(b'x',mime='audio/mp3')
        with self.assertRaises(TranscriptionError):self.make({}).transcribe(b'',mime='audio/wav')
