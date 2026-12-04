import io
import struct
import wave
from hashlib import sha256
from unittest import TestCase
import _bootstrap
from unicare_scribe.adapters.capture.wav import inspect_wav
from unicare_scribe.adapters.capture.buffer import AudioBuffer
from unicare_scribe.application.errors import ApplicationError


def wav(frames=160,rate=16000,channels=1,width=2):
    output=io.BytesIO()
    with wave.open(output,'wb') as stream:
        stream.setnchannels(channels);stream.setsampwidth(width);stream.setframerate(rate)
        stream.writeframes(b'\0'*frames*channels*width)
    return output.getvalue()


def riff(body):return b'RIFF'+struct.pack('<I',len(body)+4)+b'WAVE'+body


class TestCaptureWav(TestCase):
    def reject(self,data,code=None):
        with self.assertRaises(ApplicationError) as caught:inspect_wav(data)
        if code:self.assertEqual(caught.exception.code,code)

    def test_profiles_and_exact_limit(self):
        for rate in (16000,24000,48000):
            data=wav(rate*60,rate)
            result=inspect_wav(data)
            self.assertEqual(result['duration_ms'],60000)
            self.assertEqual(result['sample_frames'],rate*60)
            self.assertEqual(result['audio_sha256'],sha256(data).hexdigest())
            self.reject(wav(rate*60+1,rate),'audio_duration_exceeded')

    def test_container_and_frame_truncation(self):
        data=wav()
        for malformed in (b'',data[:-1],data+b'x',b'OggS'+data[4:],data[:20]):self.reject(malformed)
        self.reject(wav(0),'invalid_audio_frames')
        # Adjust all lengths to make a structurally complete file with half a sample.
        body=data[12:40]+struct.pack('<I',1)+b'x\0'
        self.reject(riff(body),'invalid_audio_frames')

    def test_forged_format_and_unsupported_profile(self):
        for data in (wav(channels=2),wav(width=1),wav(rate=44100)):
            self.reject(data,'unsupported_audio_profile')
        data=bytearray(wav());struct.pack_into('<I',data,28,1)
        self.reject(bytes(data),'invalid_audio_container')
        data=bytearray(wav());struct.pack_into('<H',data,32,4)
        self.reject(bytes(data),'invalid_audio_container')

    def test_ambiguous_chunks_and_padding(self):
        data=wav();fmt=data[12:36];pcm=data[36:]
        for body in (fmt+fmt+pcm,pcm+fmt,fmt+pcm+pcm,fmt):self.reject(riff(body))
        junk=b'JUNK'+struct.pack('<I',1)+b'x\0'
        self.assertEqual(inspect_wav(riff(junk+fmt+pcm))['sample_frames'],160)
        self.reject(riff(fmt+pcm+b'JUNK'+struct.pack('<I',1)+b'x'))
        self.reject(riff(fmt+pcm+b'LIST'+struct.pack('<I',0)),'unsupported_audio_chunk')
        self.reject(riff(junk*129+fmt+pcm))

    def test_wechat_riff_size_quirk_requires_complete_canonical_pcm(self):
        data=bytearray(wav())
        struct.pack_into('<I',data,4,len(data)+36)
        data=bytes(data)
        result=inspect_wav(data)
        self.assertEqual(result['sample_frames'],160)
        self.assertEqual(result['audio_bytes'],len(data))
        self.assertEqual(result['audio_sha256'],sha256(data).hexdigest())
        # The payload stays unchanged, including its digest, and ordinary WAV
        # readers can consume every declared PCM sample.
        with wave.open(io.BytesIO(data),'rb') as reader:
            self.assertEqual(len(reader.readframes(160)),320)
        for bad in (data[:-2],data+b'xx'):
            self.reject(bad)
            # Even if the outer size has this quirk, data length must be exact.
            adjusted=bytearray(bad)
            struct.pack_into('<I',adjusted,4,len(adjusted)+36)
            self.reject(bytes(adjusted))
        for delta in (1,8,36,43,45):
            bad=bytearray(wav())
            struct.pack_into('<I',bad,4,len(bad)-8+delta)
            self.reject(bytes(bad))
        for bad in (wav(channels=2),wav(rate=44100),wav(width=1)):
            adjusted=bytearray(bad)
            struct.pack_into('<I',adjusted,4,len(adjusted)+36)
            self.reject(bytes(adjusted),'unsupported_audio_profile')
        bad=bytearray(data);struct.pack_into('<I',bad,28,1)
        self.reject(bytes(bad),'invalid_audio_container')
        base=wav()
        for body in (base[12:]+base[36:],base[12:]+b'JUNK'+struct.pack('<I',0)):
            bad=bytearray(riff(body));struct.pack_into('<I',bad,4,len(bad)+36)
            self.reject(bytes(bad))

    def test_observed_wechat_three_field_header_signature(self):
        # Exact sizes/format from the real-device structural log; synthetic PCM.
        good=wav((156010-44)//2)
        broken=bytearray(good)
        struct.pack_into('<I',broken,4,len(broken)+36)
        struct.pack_into('<I',broken,40,len(broken))
        struct.pack_into('<H',broken,32,4)
        broken=bytes(broken)
        result=inspect_wav(broken)
        self.assertEqual(result['sample_frames'],77983)
        self.assertEqual(result['duration_ms'],4874)
        self.assertEqual(result['audio_sha256'],sha256(broken).hexdigest())
        self.assertEqual(result['audio_bytes'],156010)
        with wave.open(io.BytesIO(broken),'rb') as reader:
            self.assertEqual(reader.readframes(reader.getnframes()),good[44:])
        # Truncation, append, one-field mutations, wrong profile and duration
        # cannot be laundered through the narrowly recognized signature.
        for bad in (broken[:-2],broken+b'xx',broken[:-1]):
            self.reject(bad)
        for offset,value,fmt in ((4,len(broken)+35,'<I'),(40,len(broken)-2,'<I'),
                                 (32,2,'<H'),(22,2,'<H'),(24,48000,'<I'),
                                 (28,64000,'<I'),(34,8,'<H')):
            bad=bytearray(broken);struct.pack_into(fmt,bad,offset,value)
            self.reject(bytes(bad))
        for frames in (0,16000*60+1):
            bad=bytearray(wav(frames))
            struct.pack_into('<I',bad,4,len(bad)+36)
            struct.pack_into('<I',bad,40,len(bad))
            struct.pack_into('<H',bad,32,4)
            self.reject(bytes(bad))

    def test_buffer_integrity_is_not_audio_validity(self):
        data=wav();buffer=AudioBuffer(max_bytes=4096,max_chunk_bytes=4096,expires_in=60)
        buffer.append(0,data[:20]);buffer.append(1,data[20:])
        manifest=buffer.finish(last_seq=1,total_bytes=len(data),audio_sha256=sha256(data).hexdigest())
        info=inspect_wav(buffer.content())
        self.assertEqual(manifest['audio_sha256'],info['audio_sha256'])
        bad=AudioBuffer(max_bytes=32,max_chunk_bytes=32,expires_in=60)
        bad.append(0,b'not audio');bad.finish(last_seq=0,total_bytes=9,audio_sha256=sha256(b'not audio').hexdigest())
        self.reject(bad.content())
