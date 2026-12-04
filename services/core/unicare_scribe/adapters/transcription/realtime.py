"""Streaming ASR (边说边转) over the DashScope Qwen-ASR-Realtime WebSocket protocol — technical validation.

Protocol (OpenAI-realtime style, model qwen3-asr-flash-realtime):
  client: session.update {input_audio_format:pcm, sample_rate:16000, input_audio_transcription:{language, corpus:{text}},
          turn_detection:{type:server_vad, ...}} → input_audio_buffer.append {audio: base64 PCM16} … → session.finish
  server: session.created/updated, conversation.item.input_audio_transcription.text {item_id, text, stash} (partial:
          text = confirmed prefix, stash = provisional suffix), ….completed {item_id, transcript}, ….failed, error,
          session.finished.
Server VAD splits a dictation into items at pauses; the final transcript is the completed items in order.

Not wired into the capture flow yet (see docs/STREAMING-ASR-PROPOSAL.md). Audio is sent in memory only.
"""
import base64
import json
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

from ...ports.transcription import TranscriptionError

MAX_CONTEXT_CHARS = 2000
MAX_TRANSCRIPT_CHARS = 20000


def _event_id():
    return 'event_' + uuid4().hex[:20]


class RealtimeTranscriber:
    def __init__(self, *, endpoint, model, api_key, language='zh', silence_ms=800, connect=None, timeout=15):
        url = urlsplit(endpoint)
        if url.scheme not in ('wss', 'ws') or not url.hostname or url.username or url.password or url.fragment \
                or (url.scheme == 'ws' and url.hostname not in ('localhost', '127.0.0.1', '::1')):
            raise TranscriptionError('invalid_asr_endpoint')
        if not model.strip() or len(model) > 128 or not 200 <= silence_ms <= 6000:
            raise TranscriptionError('invalid_asr_configuration')
        self.endpoint = endpoint; self.model = model; self.api_key = api_key; self.language = language
        self.silence_ms = silence_ms; self.timeout = timeout; self._connect = connect

    def url(self):
        return self.endpoint + ('&' if '?' in self.endpoint else '?') + 'model=' + self.model

    def session(self, *, context=None, on_partial=None):
        connect = self._connect
        if connect is None:
            from websockets.sync.client import connect
        try:
            ws = connect(self.url(), additional_headers={'Authorization': 'Bearer ' + self.api_key, 'OpenAI-Beta': 'realtime=v1'},
                         open_timeout=self.timeout, max_size=2 ** 20)
        except TranscriptionError:
            raise
        except Exception:
            raise TranscriptionError('asr_unavailable', True) from None
        return RealtimeSession(ws, self, context=context, on_partial=on_partial)


class RealtimeSession:
    """One dictation. send() PCM16 16 kHz mono bytes as they are recorded; finish() returns the final transcript.
    on_partial(preview) is called from the receiver thread with the best current text (completed + text + stash)."""

    def __init__(self, ws, config, *, context=None, on_partial=None):
        self.ws = ws; self.on_partial = on_partial
        self.items = {}; self.order = []; self.partial = {}; self.error = None
        self.finished = threading.Event(); self.first_partial_at = None; self.lock = threading.Lock()
        transcription = {'language': config.language}
        if isinstance(context, str) and context.strip():
            transcription['corpus'] = {'text': ''.join(ch for ch in context if ch.isprintable())[:MAX_CONTEXT_CHARS]}
        self._send({'type': 'session.update', 'session': {'modalities': ['text'], 'input_audio_format': 'pcm', 'sample_rate': 16000,
                    'input_audio_transcription': transcription,
                    'turn_detection': {'type': 'server_vad', 'threshold': 0.2, 'silence_duration_ms': config.silence_ms}}})
        self.receiver = threading.Thread(target=self._receive, daemon=True); self.receiver.start()

    def _send(self, event):
        event = dict(event, event_id=_event_id())
        try:
            self.ws.send(json.dumps(event, ensure_ascii=False))
        except Exception:
            raise TranscriptionError('asr_network_error', True) from None

    def send(self, pcm):
        if self.error:
            raise self.error
        if type(pcm) is not bytes or not pcm or len(pcm) % 2:
            raise TranscriptionError('invalid_audio_frames')
        self._send({'type': 'input_audio_buffer.append', 'audio': base64.b64encode(pcm).decode()})

    def _item(self, item_id):
        if item_id not in self.order:
            self.order.append(item_id)

    def preview(self):
        with self.lock:
            return ''.join(self.items.get(i) if i in self.items else self.partial.get(i, '') for i in self.order)

    def _receive(self):
        try:
            for raw in self.ws:
                event = json.loads(raw)
                kind = event.get('type')
                if kind == 'conversation.item.input_audio_transcription.text':
                    with self.lock:
                        self._item(event['item_id'])
                        self.partial[event['item_id']] = (event.get('text') or '') + (event.get('stash') or '')
                    if self.first_partial_at is None:
                        self.first_partial_at = time.monotonic()
                    if self.on_partial:
                        self.on_partial(self.preview())
                elif kind == 'conversation.item.input_audio_transcription.completed':
                    with self.lock:
                        self._item(event['item_id'])
                        self.items[event['item_id']] = event.get('transcript') or ''
                    if self.on_partial:
                        self.on_partial(self.preview())
                elif kind == 'conversation.item.input_audio_transcription.failed':
                    with self.lock:
                        self._item(event['item_id']); self.items[event['item_id']] = ''
                elif kind == 'error':
                    self.error = TranscriptionError('asr_request_rejected')
                    break
                elif kind == 'session.finished':
                    break
        except Exception:
            if not self.finished.is_set():
                self.error = self.error or TranscriptionError('asr_network_error', True)
        finally:
            self.finished.set()

    def finish(self, timeout=15):
        """Ends the dictation and waits for the last items. Returns the verbatim transcript."""
        if not self.finished.is_set():
            self._send({'type': 'session.finish'})
        if not self.finished.wait(timeout):
            self.close()
            raise TranscriptionError('asr_timeout', True)
        self.close()
        if self.error:
            raise self.error
        with self.lock:
            pending = [i for i in self.order if i not in self.items]
            if pending:
                raise TranscriptionError('asr_output_incomplete')
            text = ''.join(self.items[i] for i in self.order)
        if len(text) > MAX_TRANSCRIPT_CHARS:
            raise TranscriptionError('invalid_asr_response')
        if not text.strip():
            raise TranscriptionError('empty_transcript')
        return text

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass
