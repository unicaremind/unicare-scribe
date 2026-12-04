from hashlib import sha256
from unittest import TestCase
import _bootstrap
from unicare_scribe.adapters.capture.buffer import AudioBuffer
from unicare_scribe.application.errors import ApplicationError


class TestCapture(TestCase):
    def setUp(self):
        self.now=0
        self.audio=AudioBuffer(max_bytes=8,max_chunk_bytes=4,max_chunks=3,
                               expires_in=30,clock=lambda:self.now)

    def assertCode(self, code, fn):
        with self.assertRaises(ApplicationError) as caught:fn()
        self.assertEqual(caught.exception.code,code)

    def finish(self, data=b'abcd', **changes):
        args=dict(last_seq=1,total_bytes=len(data),audio_sha256=sha256(data).hexdigest())
        args.update(changes)
        return self.audio.finish(**args)

    def test_contiguous_duplicate_and_verified_manifest(self):
        self.assertEqual(self.audio.append(0,b'ab')['received_bytes'],2)
        self.audio.append(1,b'cd')
        self.assertEqual(self.audio.append(0,b'ab')['last_contiguous_seq'],1)
        self.assertCode('audio_chunk_conflict',lambda:self.audio.append(0,b'xx'))
        result=self.finish()
        self.assertEqual(result['audio_bytes'],4)
        result['audio_bytes']=999
        self.assertEqual(self.finish()['audio_bytes'],4)
        self.assertEqual(self.audio.content(),b'abcd')
        self.assertCode('recording_finalized',lambda:self.audio.append(2,b'ef'))
        self.assertEqual(self.audio.append(1,b'cd')['received_bytes'],4)

    def test_gap_and_bad_finish_can_resume_without_discarding_bytes(self):
        self.audio.append(0,b'ab')
        self.assertCode('audio_chunk_gap',lambda:self.audio.append(2,b'ef'))
        self.assertCode('audio_incomplete',lambda:self.finish())
        self.assertCode('audio_not_finalized',self.audio.content)
        self.audio.append(1,b'cd')
        self.assertCode('audio_digest_mismatch',lambda:self.finish(data=b'abce'))
        self.assertCode('audio_incomplete',lambda:self.finish(total_bytes=3))
        self.finish()
        self.assertEqual(self.audio.content(),b'abcd')

    def test_limits_and_types_do_not_consume_sequence(self):
        for seq,data in [(True,b'a'),(-1,b'a'),(0,''),(0,b'')]:
            self.assertCode('invalid_audio_chunk',lambda:self.audio.append(seq,data))
        self.assertCode('audio_chunk_too_large',lambda:self.audio.append(0,b'12345'))
        self.audio.append(0,b'1234');self.audio.append(1,b'5678')
        self.assertCode('audio_too_large',lambda:self.audio.append(2,b'9'))
        self.assertCode('invalid_audio_manifest',lambda:self.finish(last_seq=True))
        self.assertCode('invalid_audio_manifest',lambda:self.finish(audio_sha256='z'*64))

    def test_expiry_and_cancel_forbid_replay_or_content(self):
        self.audio.append(0,b'ab');self.audio.append(1,b'cd');self.finish()
        self.now=30
        for fn in (self.audio.content,self.finish,lambda:self.audio.append(0,b'ab')):
            self.assertCode('recording_expired',fn)
        self.assertEqual(self.audio._chunks,[])
        other=AudioBuffer(max_bytes=4,max_chunk_bytes=4,expires_in=20)
        other.close()
        self.assertCode('recording_closed',lambda:other.append(0,b'a'))

    def test_chunk_count_bound_and_configuration(self):
        for seq in range(3):self.audio.append(seq,b'a')
        self.assertCode('audio_too_large',lambda:self.audio.append(3,b'a'))
        for expiry in (0,1801,float('nan'),True):
            with self.assertRaises(ValueError):AudioBuffer(max_bytes=4,max_chunk_bytes=4,expires_in=expiry)
