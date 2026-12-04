"""Provider-independent candidate extraction boundary."""
from typing import Protocol


class ExtractionError(ValueError):
    def __init__(self,code,retryable=False):
        self.code=code;self.retryable=retryable
        super().__init__(code)


class Extractor(Protocol):
    fingerprint: str
    def extract(self,*,draft_id: str,base_revision: int,source: dict)->dict: ...
