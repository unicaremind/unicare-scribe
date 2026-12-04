"""Durable stored-audio ASR. Unknown outcomes are never automatically regenerated."""
import re
from uuid import NAMESPACE_URL, uuid5
from ..ports.transcription import TranscriptionError
from .errors import ApplicationError

MAX_SEGMENTS=256
_BREAK=re.compile(r'(?<=[。！？!?；;\n])')


def segment(text):
    """Split at sentence punctuation only; text is kept byte-for-byte, just partitioned."""
    parts=[]
    for piece in _BREAK.split(text):
        # Whitespace-only pieces stay attached to a neighbour so segments concatenate back to the text.
        if parts and (not piece.strip() or not parts[-1].strip()):parts[-1]+=piece
        elif piece:parts.append(piece)
    if not parts or not text.strip():raise TranscriptionError('empty_transcript',outcome='completed')
    if len(parts)>MAX_SEGMENTS:
        size=-(-len(parts)//MAX_SEGMENTS)
        parts=[''.join(parts[i:i+size]) for i in range(0,len(parts),size)]
    return [{'segment_id':'s%d'%(i+1),'text':p} for i,p in enumerate(parts)]


class TranscriptionWorker:
    def __init__(self,tasks,transcriber,*,service_id,max_attempts=3,memory=None):
        self.tasks=tasks;self.transcriber=transcriber;self.service_id=service_id;self.memory=memory
        self.max_attempts=max_attempts

    def run_once(self):
        claim=self.tasks.claim(self.transcriber.fingerprint,max_attempts=self.max_attempts)
        if claim is None:return 'idle'
        if claim['state']!='result_ready':
            context=claim.get('context')
            if not getattr(self.tasks,'manages_context',False) and not claim.get('context_frozen') and self.memory is not None and claim.get('doctor_id'):
                try:context=self.memory.asr_context(claim['workspace_id'],claim['doctor_id'])
                except Exception:context=None
            # Freeze the exact bounded context before the potentially billable call.
            if isinstance(context,str):context=''.join(ch for ch in context if ch.isprintable()).strip()[:600] or None
            else:context=None
            try:context=self.tasks.dispatch(claim,context)
            except ApplicationError as exc:return 'context_blocked' if exc.code=='asr_context_revoked' else 'lease_lost'
            try:
                if context:text=self.transcriber.transcribe(claim['content'],mime='audio/wav',context=context)
                else:text=self.transcriber.transcribe(claim['content'],mime='audio/wav')
                segments=segment(text)
                from ..adapters.persistence.postgres import digest
                payload={'request_id':str(uuid5(NAMESPACE_URL,'unicare-scribe:asr-final:'+claim['recording_id'])),
                         'draft_id':claim['draft_id'],'recording_id':claim['recording_id'],'source_id':claim['source_id'],
                         'base_revision':claim['base_revision'],'transcript_revision':1,
                         'audio_sha256':claim['audio_sha256'],'audio_bytes':claim['audio_bytes'],
                         'last_chunk_seq':claim['last_chunk_seq'],'complete':True,
                         'segments':segments,'transcript_digest':digest(segments)}
            except TranscriptionError as exc:
                try:return self.tasks.fail(claim,exc,max_attempts=self.max_attempts)
                except ApplicationError:return 'lease_lost'
            except Exception:
                try:return self.tasks.fail(claim,TranscriptionError('asr_internal_error'),max_attempts=self.max_attempts)
                except ApplicationError:return 'lease_lost'
            # Save errors are not provider failures. A crashed unsaved result becomes unknown after lease expiry.
            for save_attempt in range(2):
                try:
                    self.tasks.save_result(claim,payload)
                    break
                except ApplicationError:return 'lease_lost'
                except Exception:
                    if save_attempt:raise
        try:
            self.tasks.handoff(claim,self.service_id)
            return 'completed'
        except Exception:
            # If the commit succeeded but its acknowledgment was lost, completed is already durable.
            # Otherwise release only the delivery lease; never regenerate the transcript.
            try:self.tasks.release_result(claim)
            except Exception:pass
            return 'handoff_pending'
