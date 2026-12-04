"""语音改稿: a short clip becomes editor text only; nothing is stored or changed on the draft."""
import struct
from unittest import TestCase
import _bootstrap
from fastapi.testclient import TestClient
from unicare_scribe.adapters.http.app import create_app
from unicare_scribe.ports.transcription import TranscriptionError
import test_connotation_qc as _qc_tests


def wav(seconds=1,rate=16000):
    data=b'\0\0'*int(rate*seconds)
    return b'RIFF'+struct.pack('<I',36+len(data))+b'WAVEfmt '+struct.pack('<IHHIIHH',16,1,1,rate,rate*2,2,16)+b'data'+struct.pack('<I',len(data))+data


class ASR:
    fingerprint='f'
    def __init__(self,result='阿莫西林 胶囊'):self.result=result;self.calls=[]
    def transcribe(self,audio,*,mime,context=None):
        self.calls.append((len(audio),context))
        if isinstance(self.result,Exception):raise self.result
        return self.result


class Worker:
    def __init__(self,asr,memory=None):self.transcriber=asr;self.memory=memory
    def run_once(self):return 'idle'


class Memory:
    def asr_context(self,ws,doc):return '常用：阿莫西林'


class TestFieldDictation(TestCase):
    setUp=_qc_tests.TestHTTP.setUp

    def make(self,asr,memory=None):
        return TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',
                                     upload_wav=True,asr_worker=Worker(asr,memory)))

    def post(self,c,body,ctype='audio/wav'):
        return c.post(f'/api/drafts/{_qc_tests.DRAFT}/field-dictation',headers=dict(self.h,**{'Content-Type':ctype}),content=body)

    def test_returns_text_with_habit_context_and_stores_nothing(self):
        asr=ASR();c=self.make(asr,Memory())
        r=self.post(c,wav());self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json(),{'text':'阿莫西林 胶囊'})
        self.assertEqual(asr.calls[0][1],'常用：阿莫西林')
        self.assertEqual(self.repo.reads,1)  # ownership/TTL check only; no write path touched

    def test_rejections(self):
        c=self.make(ASR())
        self.assertEqual(self.post(c,wav(),'application/json').status_code,415)
        self.assertEqual(self.post(c,wav(21)).json()['error']['code'],'audio_duration_exceeded')
        self.assertEqual(self.post(c,b'RIFFxxxxWAVE').status_code,422)
        self.assertEqual(c.post(f'/api/drafts/{_qc_tests.DRAFT}/field-dictation',content=wav(),headers={'Content-Type':'audio/wav'}).status_code,401)
        self.assertEqual(self.post(self.make(ASR('   ')),wav()).json()['error']['code'],'empty_transcript')
        self.assertEqual(self.post(self.make(ASR(TranscriptionError('asr_timeout',True))),wav()).status_code,503)
        self.repo.snap=None
        self.assertEqual(self.post(c,wav()).json()['error']['code'],'draft_empty')

    def test_not_configured(self):
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver'))
        self.assertEqual(self.post(c,wav()).status_code,404)
