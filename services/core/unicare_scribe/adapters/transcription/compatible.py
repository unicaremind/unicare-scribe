"""OpenAI-compatible chat transport carrying one inline audio clip (e.g. DashScope qwen3-asr-flash).

Audio is sent as a base64 data URI in memory; nothing is written to disk or exposed via a URL.
The transcript is returned verbatim: no inverse text normalization, punctuation repair or polishing.
"""
import base64
from hashlib import sha256
import json
import time
from urllib.parse import urlsplit
from ...ports.transcription import TranscriptionError

MAX_AUDIO_BYTES=8_000_000
MAX_TRANSCRIPT_CHARS=20000
MAX_CONTEXT_CHARS=600


def clean_context(value):
    if not isinstance(value,str):return None
    value=''.join(ch for ch in value if ch.isprintable()).strip()
    return value[:MAX_CONTEXT_CHARS] or None


class CompatibleTranscriber:
    def __init__(self,*,endpoint,model,api_key='',timeout=60,transport=None):
        url=urlsplit(endpoint)
        if (url.scheme not in ('http','https') or not url.hostname or url.username or url.password
            or url.query or url.fragment or (url.scheme=='http' and url.hostname not in ('localhost','127.0.0.1','::1'))):
            raise TranscriptionError('invalid_asr_endpoint')
        if not model.strip() or len(model)>128 or not 1<=timeout<=120:
            raise TranscriptionError('invalid_asr_configuration')
        self.endpoint=endpoint.rstrip('/');self.model=model;self.api_key=api_key;self.timeout=timeout
        self.transport=transport or self._request
        signature=json.dumps([self.endpoint,model,timeout,'itn=false'],separators=(',',':'))
        self.fingerprint=sha256(signature.encode()).hexdigest()

    def _request(self,payload):
        import httpx
        deadline=time.monotonic()+self.timeout
        headers={'Content-Type':'application/json','Accept-Encoding':'identity'}
        if self.api_key:headers['Authorization']='Bearer '+self.api_key
        try:
            # No redirects or environment proxies for patient audio.
            with httpx.Client(timeout=httpx.Timeout(min(30,self.timeout),connect=min(5,self.timeout)),
                              follow_redirects=False,trust_env=False) as client:
                with client.stream('POST',self.endpoint+'/chat/completions',headers=headers,json=payload) as response:
                    if response.status_code!=200:
                        transient=response.status_code in (408,429) or response.status_code>=500
                        raise TranscriptionError('asr_unavailable' if transient else 'asr_request_rejected',transient,
                            outcome='unknown' if transient else 'rejected')
                    content=bytearray()
                    for chunk in response.iter_raw():
                        if time.monotonic()>deadline:raise TranscriptionError('asr_timeout',True)
                        if len(content)+len(chunk)>1048576:raise TranscriptionError('asr_response_too_large',outcome='completed')
                        content.extend(chunk)
                    return json.loads(content)
        except TranscriptionError:raise
        except httpx.TimeoutException:raise TranscriptionError('asr_timeout',True) from None
        except httpx.TransportError:raise TranscriptionError('asr_network_error',True) from None
        except (ValueError,UnicodeError):raise TranscriptionError('invalid_asr_response',outcome='completed') from None

    def transcribe(self,audio,*,mime,context=None):
        """context: optional vocabulary hint (the doctor's habit memory). It only biases recognition of
        words actually spoken; it is sent as the system message qwen3-asr uses for contextual biasing."""
        if mime!='audio/wav':raise TranscriptionError('unsupported_audio_format',outcome='not_dispatched')
        if type(audio) is not bytes or not audio or len(audio)>MAX_AUDIO_BYTES:raise TranscriptionError('audio_too_large',outcome='not_dispatched')
        messages=[{'role':'user','content':[{'type':'input_audio','input_audio':{
                     'data':'data:'+mime+';base64,'+base64.b64encode(audio).decode()}}]}]
        context=clean_context(context)
        if context:messages.insert(0,{'role':'system','content':[{'type':'text','text':context}]})
        payload={'model':self.model,'stream':False,'asr_options':{'enable_itn':False},'messages':messages}
        try:
            result=self.transport(payload)
            choice=result['choices'][0]
            if choice.get('finish_reason')!='stop':raise TranscriptionError('asr_output_incomplete',outcome='completed')
            text=choice['message']['content']
            if not isinstance(text,str) or len(text)>MAX_TRANSCRIPT_CHARS:raise TranscriptionError('invalid_asr_response',outcome='completed')
            if not text.strip():raise TranscriptionError('empty_transcript',outcome='completed')
            return text
        except TranscriptionError:raise
        except (KeyError,IndexError,TypeError):raise TranscriptionError('invalid_asr_response',outcome='completed') from None
