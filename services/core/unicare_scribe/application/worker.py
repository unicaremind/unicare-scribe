"""One extraction per claimed attempt (initial or 补录 append); inference never holds a DB transaction."""
from ..contracts import ContractError
from ..ports.extraction import ExtractionError
from ..domain.processing import process_initial
from .errors import ApplicationError


class InitialWorker:
    def __init__(self,jobs,extractor,policies):
        self.jobs=jobs;self.extractor=extractor;self.policies=dict(policies)

    def run_once(self):
        claim=self.jobs.claim(self.extractor.fingerprint)
        if claim is None:return 'idle'
        if claim.get('discarded'):return 'failed'
        try:
            policy=self.policies.get(claim['template_hash'])
            if policy is None:raise ExtractionError('template_unavailable')
            if claim.get('base_revision',1)>1:return self.run_append(claim,policy)
            batch=self.extractor.extract(draft_id=claim['draft_id'],base_revision=1,source=claim['source'])
            result=process_initial(claim['draft_id'],1,'extractor@'+self.extractor.fingerprint,
                claim['visit_type'],claim['expires_at'],[claim['source']],batch,policy=policy)
            self.jobs.repo.publish_initial(claim['actor'],claim['draft_id'],result,
                job_id=claim['job_id'],lease_token=claim['lease_token'])
            return 'completed'
        except ExtractionError as exc:
            return 'failed' if self.jobs.fail(claim,code=exc.code,retryable=exc.retryable) else 'lease_lost'
        except ApplicationError:
            return 'failed' if self.jobs.fail(claim,code='publication_rejected',retryable=False) else 'lease_lost'
        except Exception:
            # Unexpected failures get no automatic billable retry. DB errors in
            # claim/fail propagate to the supervisor without being marked complete.
            return 'failed' if self.jobs.fail(claim,code='processing_failed',retryable=False) else 'lease_lost'

    def run_append(self,claim,policy):
        """补录: extraction failure never loses the dictation. The transcript is published as an unassigned
        source (empty candidate batch) so the doctor can classify it by hand, with no billable retry."""
        try:
            batch=self.extractor.extract(draft_id=claim['draft_id'],base_revision=claim.get('current_revision',claim['base_revision']),source=claim['source'])
        except ExtractionError as exc:
            if exc.retryable and claim.get('attempts',1)<2:
                return 'failed' if self.jobs.fail(claim,code=exc.code,retryable=True) else 'lease_lost'
            batch={'base_revision':claim['base_revision'],'candidates':[]}
        try:
            self.jobs.repo.publish_append(claim['actor'],claim['draft_id'],claim['source'],batch,policy=policy,
                job_id=claim['job_id'],lease_token=claim['lease_token'])
        except (ApplicationError,ContractError) as exc:
            if getattr(exc,'code',None) in ('job_lease_lost','job_not_pending'):return 'lease_lost'
            try:
                # Candidates that cannot be merged still must not lose the text: publish the source alone.
                self.jobs.repo.publish_append(claim['actor'],claim['draft_id'],claim['source'],
                    {'base_revision':0,'candidates':[]},policy=policy,job_id=claim['job_id'],lease_token=claim['lease_token'])
            except (ApplicationError,ContractError):
                return 'failed' if self.jobs.fail(claim,code='publication_rejected',retryable=False) else 'lease_lost'
        return 'completed'
