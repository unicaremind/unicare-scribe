"""Bounded, ordered audio assembly for a future authenticated upload adapter.

An ACK means received bytes, never persisted source or successful transcription.
Instances belong to one recording and must be serialized by their owning adapter.
"""
from hashlib import sha256
from time import monotonic
from ...application.errors import ApplicationError


class AudioBuffer:
    def __init__(self, *, max_bytes, expires_in, clock=monotonic,
                 max_chunk_bytes=262144, max_chunks=4096):
        # Caller derives expiry from authenticated recording and draft deadlines.
        if (type(max_bytes) is not int or not 0 < max_bytes <= 16777216
                or type(max_chunk_bytes) is not int or not 0 < max_chunk_bytes <= max_bytes
                or type(max_chunks) is not int or not 0 < max_chunks <= 4096
                or isinstance(expires_in, bool) or not 0 < expires_in <= 1800):
            raise ValueError('invalid_capture_limits')
        self._clock=clock
        self._deadline=clock()+expires_in
        self._limit=max_bytes
        self._chunk_limit=max_chunk_bytes
        self._max_chunks=max_chunks
        self._chunks=[]
        self._size=0
        self._closed=False
        self._final=None

    def _live(self):
        if self._clock() >= self._deadline:
            self.close()
            raise ApplicationError('recording_expired',410)
        if self._closed:
            raise ApplicationError('recording_closed',410)

    def append(self, seq, payload):
        self._live()
        if type(seq) is not int or seq < 0 or type(payload) is not bytes or not payload:
            raise ApplicationError('invalid_audio_chunk',422)
        if len(payload)>self._chunk_limit:
            raise ApplicationError('audio_chunk_too_large',413)
        if seq<len(self._chunks):
            if self._chunks[seq]!=payload:
                raise ApplicationError('audio_chunk_conflict',409)
            return {'last_contiguous_seq':len(self._chunks)-1,'received_bytes':self._size}
        if self._final is not None:
            raise ApplicationError('recording_finalized',409)
        if seq!=len(self._chunks):
            raise ApplicationError('audio_chunk_gap',409)
        if len(self._chunks)>=self._max_chunks or self._size+len(payload)>self._limit:
            raise ApplicationError('audio_too_large',413)
        self._chunks.append(payload)
        self._size+=len(payload)
        return {'last_contiguous_seq':seq,'received_bytes':self._size}

    def finish(self, *, last_seq, total_bytes, audio_sha256):
        self._live()
        if (type(last_seq) is not int or type(total_bytes) is not int
                or type(audio_sha256) is not str or len(audio_sha256)!=64
                or any(c not in '0123456789abcdef' for c in audio_sha256)):
            raise ApplicationError('invalid_audio_manifest',422)
        if not self._chunks or last_seq!=len(self._chunks)-1 or total_bytes!=self._size:
            raise ApplicationError('audio_incomplete',409)
        actual=sha256()
        for chunk in self._chunks:actual.update(chunk)
        if actual.hexdigest()!=audio_sha256:
            raise ApplicationError('audio_digest_mismatch',422)
        self._final={'last_chunk_seq':last_seq,'audio_bytes':self._size,'audio_sha256':actual.hexdigest()}
        return dict(self._final)

    def content(self):
        self._live()
        if self._final is None:
            raise ApplicationError('audio_not_finalized',409)
        return b''.join(self._chunks)

    def close(self):
        # Release references, not a claim of secure erasure of immutable bytes.
        self._chunks.clear()
        self._size=0
        self._final=None
        self._closed=True
