"""Provider-independent speech-to-text boundary for stored capture audio."""
from typing import Protocol


class TranscriptionError(ValueError):
    def __init__(self,code,retryable=False,*,outcome="unknown"):
        if outcome not in ("unknown","not_dispatched","rejected","completed"):raise ValueError("invalid_asr_outcome")
        self.outcome=outcome
        self.code=code;self.retryable=retryable
        super().__init__(code)


class Transcriber(Protocol):
    fingerprint: str
    def transcribe(self,audio: bytes,*,mime: str,context: str|None=None)->str: ...
