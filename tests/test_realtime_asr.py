"""边说边转 adapter against a scripted fake of the DashScope realtime protocol."""
import json
import queue
from unittest import TestCase
import _bootstrap
from unicare_scribe.adapters.transcription.realtime import RealtimeTranscriber
from unicare_scribe.ports.transcription import TranscriptionError


class FakeWS:
    """Replies to the client like the service: partials while audio arrives, completed items, finished on finish."""
    def __init__(self, script):
        self.sent = []; self.inbox = queue.Queue(); self.script = script; self.closed = False; self.audio = 0

    def send(self, raw):
        e = json.loads(raw); self.sent.append(e)
        if e['type'] == 'input_audio_buffer.append':
            self.audio += 1
            for reply in self.script.get(('audio', self.audio), []): self.inbox.put(reply)
        if e['type'] == 'session.finish':
            for reply in self.script.get('finish', []): self.inbox.put(reply)

    def __iter__(self):
        while True:
            item = self.inbox.get()
            if item is None: return
            yield json.dumps(item, ensure_ascii=False)
            if item.get('type') == 'session.finished': return

    def close(self):
        self.closed = True; self.inbox.put(None)


def text(item, t, stash=''):
    return {'type': 'conversation.item.input_audio_transcription.text', 'item_id': item, 'text': t, 'stash': stash}


def done(item, t):
    return {'type': 'conversation.item.input_audio_transcription.completed', 'item_id': item, 'transcript': t}


class TestRealtime(TestCase):
    def make(self, script):
        ws = FakeWS(script); seen = {}
        def connect(url, **kw): seen.update(url=url, **kw); return ws
        return RealtimeTranscriber(endpoint='wss://asr.example/api-ws/v1/realtime', model='qwen3-asr-flash-realtime',
                                   api_key='k', connect=connect), ws, seen

    def test_partials_then_final_in_item_order_with_context(self):
        t, ws, seen = self.make({('audio', 1): [text('i1', '', '咳嗽')], ('audio', 2): [text('i1', '咳嗽', '三天'), done('i1', '咳嗽三天。')],
                                 ('audio', 3): [text('i2', '', '青霉')],
                                 'finish': [done('i2', '青霉素过敏。'), {'type': 'session.finished'}]})
        previews = []
        s = t.session(context='常用：阿莫西林\x00', on_partial=previews.append)
        for _ in range(3): s.send(b'\0\0' * 1600)
        self.assertEqual(s.finish(), '咳嗽三天。青霉素过敏。')
        update = ws.sent[0]; self.assertEqual(update['type'], 'session.update')
        self.assertEqual(update['session']['input_audio_transcription']['corpus']['text'], '常用：阿莫西林')
        self.assertEqual(update['session']['turn_detection']['type'], 'server_vad')
        self.assertEqual(seen['url'], 'wss://asr.example/api-ws/v1/realtime?model=qwen3-asr-flash-realtime')
        self.assertEqual(seen['additional_headers']['OpenAI-Beta'], 'realtime=v1')
        self.assertIn('咳嗽三天', previews[1]); self.assertEqual(previews[-1], '咳嗽三天。青霉素过敏。')
        self.assertTrue(ws.closed)

    def test_errors_are_explicit(self):
        t, ws, _ = self.make({('audio', 1): [{'type': 'error', 'error': {'code': 'x'}}]})
        s = t.session(); s.send(b'\0\0')
        with self.assertRaises(TranscriptionError) as e: s.finish()
        self.assertEqual(e.exception.code if hasattr(e.exception, 'code') else str(e.exception), 'asr_request_rejected')
        t, ws, _ = self.make({'finish': [text('i1', '', '咳'), {'type': 'session.finished'}]})
        s = t.session(); s.send(b'\0\0')
        with self.assertRaises(TranscriptionError): s.finish()  # an item never completed: incomplete, not silently cut
        t, _, _ = self.make({'finish': [{'type': 'session.finished'}]})
        s = t.session()
        with self.assertRaises(TranscriptionError): s.send(b'\0')  # odd byte count is not PCM16
        with self.assertRaises(TranscriptionError): s.finish()     # nothing said: empty transcript
        for bad in ('https://x/v1', 'ws://remote.example/v1', 'wss://user:pw@x/v1'):
            with self.assertRaises(TranscriptionError): RealtimeTranscriber(endpoint=bad, model='m', api_key='k')
