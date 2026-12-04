"""Authenticated-context orchestration; no HTTP token verification in this module."""
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import select, update
from ...contracts import parse, ContractError
from ...application.errors import ApplicationError
from ...domain.editing import apply_edits
from ...domain.processing import process_initial
from ...domain.medication import edit_medication, delete_medication, create_medication, restore_medication
from ...domain.review import revise_source, undo_source_revision, review_facts, exclude_source, add_facts, assign_source
from ...rendering import prepare_output
from ...qc.f1 import run_qc, mechanical_checks_passed
from .postgres import require, utc, iso


class PostgresWorkflow:
    def __init__(self,repository,policies,output_formats=None):
        self.repository=repository
        self.policies=dict(policies)
        # 医院输出格式 by device profile_version ('his:<id>@<v>'); see rendering/formats.py.
        self.output_formats=dict(output_formats or {})

    def output_format(self,device):
        v=device['profile_version']
        if device['host_profile']!='plain_lines' or not str(v).startswith('his:'):return None
        fmt=self.output_formats.get(v)
        require(fmt is not None,'unsupported_host_profile',422)
        return fmt

    def policy(self,tx):
        policy=self.policies.get(tx.row['template_hash'])
        require(policy is not None,'template_unavailable',503)
        return policy

    def change(self,actor,draft_id,operation,request):
        definitions={'edit':'EditFields','review':'ReviewFacts','exclude':'ExcludeSource','add':'AddFacts','revise-source':'ReviseSource','assign-source':'AssignSource','edit-medication':'EditMedicationGroup','delete-medication':'DeleteMedicationGroup','create-medication':'CreateMedicationGroup'}
        transitions={'edit':apply_edits,'review':review_facts,'exclude':exclude_source,'add':add_facts,'revise-source':revise_source,'assign-source':assign_source,'edit-medication':edit_medication,'delete-medication':delete_medication,'create-medication':create_medication}
        require(operation in definitions,'unknown_operation',422)
        request=parse('requests',definitions[operation],request)
        with self.repository.transaction(actor,draft_id) as tx:
            prior=tx.replay(operation,request)
            if prior:return tx.revision_at(prior['revision'])
            tx.check_write(request['base_revision'],request.get('expected_confirmation_id'))
            current=tx.current();require('snapshot' in current,'draft_not_ready')
            try:
                result=transitions[operation](current['snapshot'],request,actor_id=actor.doctor_id,policy=self.policy(tx))
            except ContractError as exc:
                if operation in ('revise-source','assign-source') and str(exc)=='source_span_changed':
                    raise ApplicationError('source_span_changed',409) from None
                raise
            tx.write_revision(result['snapshot'],result['qc'])
            reference={'revision':result['snapshot']['revision']}
            if operation=='delete-medication':reference['item_id']=request['item_id']
            tx.remember(operation,request,reference)
            tx.audit(operation,result['snapshot']['revision'])
            return tx.current()

    def undo_source_revision(self,actor,draft_id,request):
        request=parse('requests','UndoSourceRevision',request)
        with self.repository.transaction(actor,draft_id) as tx:
            prior=tx.replay('undo-source-revision',request)
            if prior:return tx.revision_at(prior['revision'])
            tx.check_write(request['base_revision'],request.get('expected_confirmation_id'))
            table=tx.t['idempotency_records']
            reference=tx.c.execute(select(table.c.result_ref).where(table.c.workspace_id==actor.workspace_id,
                table.c.draft_id==draft_id,table.c.route=='revise-source',table.c.request_id==request['revise_request_id'])).scalar_one_or_none()
            require(reference is not None,'source_revision_undo_unavailable')
            current=tx.current();require('snapshot' in current,'draft_not_ready')
            revision=reference['revision']
            try:
                result=undo_source_revision(current['snapshot'],request,before=tx.revision_at(revision-1)['snapshot'],
                    revised=tx.revision_at(revision)['snapshot'],actor_id=actor.doctor_id,policy=self.policy(tx))
            except ContractError as exc:
                if str(exc)=='undo_already_applied':raise ApplicationError('source_revision_already_undone',409) from None
                if str(exc) in ('undo_binding_mismatch','undo_revision_mismatch','undo_target_changed','undo_source_changed',
                                'unknown_evidence_source','invalid_evidence_range'):
                    raise ApplicationError('source_revision_dependency_changed',409) from None
                raise
            tx.write_revision(result['snapshot'],result['qc'])
            tx.remember('undo-source-revision',request,{'revision':result['snapshot']['revision']})
            tx.audit('source_revision_undone',result['snapshot']['revision'])
            return tx.current()

    def undo_medication_delete(self,actor,draft_id,request):
        request=parse('requests','UndoMedicationDelete',request)
        with self.repository.transaction(actor,draft_id) as tx:
            prior=tx.replay('undo-medication-delete',request)
            if prior:return tx.revision_at(prior['revision'])
            tx.check_write(request['base_revision'],request.get('expected_confirmation_id'))
            table=tx.t['idempotency_records']
            query=select(table.c.result_ref).where(table.c.workspace_id==actor.workspace_id,
                table.c.draft_id==draft_id,table.c.route=='delete-medication',table.c.request_id==request['delete_request_id'])
            reference=tx.c.execute(query).scalar_one_or_none()
            require(reference is not None and 'item_id' in reference,'undo_not_available')
            require('undone_by' not in reference,'undo_already_applied')
            current=tx.current();require('snapshot' in current,'draft_not_ready')
            revision=reference['revision']
            try:
                result=restore_medication(current['snapshot'],request,before=tx.revision_at(revision-1)['snapshot'],
                    deleted=tx.revision_at(revision)['snapshot'],item_id=reference['item_id'],policy=self.policy(tx))
            except ContractError as exc:
                if str(exc) in ('undo_binding_mismatch','undo_revision_mismatch','undo_target_changed','undo_source_changed','unknown_evidence_source'):
                    raise ApplicationError('undo_dependency_changed',409) from None
                raise
            tx.write_revision(result['snapshot'],result['qc'])
            tx.c.execute(update(table).where(table.c.workspace_id==actor.workspace_id,table.c.draft_id==draft_id,
                table.c.route=='delete-medication',table.c.request_id==request['delete_request_id'])
                .values(result_ref=dict(reference,undone_by=request['request_id'])))
            tx.remember('undo-medication-delete',request,{'revision':result['snapshot']['revision']})
            tx.audit('medication_delete_undone',result['snapshot']['revision'])
            return tx.current()

    def recover_initial(self,actor,draft_id,request):
        request=parse('requests','RecoverInitial',request)
        with self.repository.transaction(actor,draft_id) as tx:
            prior=tx.replay('recover-initial',request)
            if prior:return tx.revision_at(prior['revision'])
            tx.check_write(request['base_revision'],None)
            recovery=tx.initial_recovery()
            require(recovery['available'],'initial_recovery_unavailable')
            result=process_initial(draft_id,1,'manual-recovery@1',tx.row['visit_type'],iso(tx.row['expires_at']),
                recovery['sources'],dict(base_revision=1,candidates=[]),policy=self.policy(tx))
            # Draft lock serializes claims/publication; cancellation also fences old leases.
            jobs,recordings=tx.t['jobs'],tx.t['recordings']
            tx.c.execute(update(jobs).where(jobs.c.draft_id==draft_id).values(state='cancelled',lease_token=None,lease_until=None))
            tx.c.execute(update(recordings).where(recordings.c.draft_id==draft_id).values(expires_at=tx.now))
            asr=tx.t['asr_tasks']
            tx.c.execute(update(asr).where(asr.c.draft_id==draft_id,asr.c.state!='completed').values(
                state='cancelled',lease_token=None,lease_until=None,result=None,context=None))
            tx.write_revision(result['snapshot'],result['qc'])
            tx.remember('recover-initial',request,{'revision':2})
            tx.audit('initial_recovered',2)
            return tx.current()

    def prepare(self,actor,draft_id,request):
        request=parse('requests','PrepareOutput',request)
        with self.repository.transaction(actor,draft_id) as tx:
            prior=tx.replay('prepare',request)
            table=tx.t['prepared_outputs']
            if prior:
                saved=tx.c.execute(select(table).where(table.c.id==prior['prepared_output_id'],table.c.draft_id==draft_id)).mappings().first()
                require(saved is not None and saved['expires_at']>tx.now and saved['revision']==tx.row['revision'],'output_expired',410)
                device=tx.device(saved['payload']['device_id'])
                require(saved['expires_at']>tx.now,'output_expired',410)
                require(device['host_profile']==saved['payload']['host_profile'] and device['profile_version']==saved['payload']['host_profile_version'],'device_profile_changed')
                return saved['payload']
            require(not tx.row['active_input'],'input_active')
            require(request['revision']==tx.row['revision'],'stale_revision')
            current=tx.current();require('snapshot' in current,'draft_not_ready')
            device=tx.device(request['device_id'])
            # Audited profiles: the BLE hub's single field, and the doctor's own clipboard (过渡输出).
            require(device['host_profile'] in ('single_field_semicolon','plain_lines'),'unsupported_host_profile',422)
            expires=min(tx.row['expires_at'],tx.now+timedelta(minutes=2))
            payload=prepare_output(current['snapshot'],request,prepared_output_id=str(uuid4()),host_profile=device['host_profile'],
                host_profile_version=device['profile_version'],expires_at=iso(expires),policy=self.policy(tx),output_format=self.output_format(device))
            require(len(payload['final_utf8'])<=device['max_codepoints'],'output_too_long',422)
            tx.c.execute(table.insert().values(id=payload['prepared_output_id'],draft_id=draft_id,revision=tx.row['revision'],payload=payload,expires_at=expires))
            tx.remember('prepare',request,{'prepared_output_id':payload['prepared_output_id']})
            return payload

    def confirm(self,actor,draft_id,request):
        request=parse('requests','Confirm',request)
        with self.repository.transaction(actor,draft_id) as tx:
            prior=tx.replay('confirm',request)
            ct=tx.t['confirmations']
            if prior:
                record=tx.c.execute(select(ct).where(ct.c.id==prior['confirmation_id'],ct.c.draft_id==draft_id)).mappings().first()
                require(record is not None and not record['revoked'] and tx.row['confirmation_id']==record['id'],'confirmation_revoked')
                require(utc(record['payload']['expires_at'])>tx.now,'confirmation_expired',410)
                device=tx.device(record['payload']['device_id'])
                require(utc(record['payload']['expires_at'])>tx.now,'confirmation_expired',410)
                require(device['profile_version']==record['payload']['host_profile_version'] and device['host_profile']==record['payload']['host_profile'],'device_profile_changed')
                return record['payload']
            tx.check_write(request['revision'],request.get('expected_confirmation_id'))
            require(not tx.processing_pending(),'processing_pending')
            current=tx.current();require('snapshot' in current,'draft_not_ready')
            snapshot,qc=current['snapshot'],current['qc'];policy=self.policy(tx)
            require(request['body_hash']==snapshot['body_hash'] and request['qc_run_id']==qc['qc_run_id'],'confirmation_binding_mismatch')
            require(mechanical_checks_passed(qc,policy=policy),'qc_not_passed',422)
            # Recompute pure safety/template rules inside the same locked transaction.
            require(mechanical_checks_passed(run_qc(snapshot,policy=policy),policy=policy),'qc_not_passed',422)
            require(not request['resolutions'],'unexpected_finding_resolution',422)
            ot=tx.t['prepared_outputs']
            prepared=tx.c.execute(select(ot).where(ot.c.id==request['prepared_output_id'],ot.c.draft_id==draft_id,ot.c.revision==snapshot['revision'])).mappings().first()
            require(prepared is not None and prepared['expires_at']>tx.now,'output_expired',410)
            p=prepared['payload'];device=tx.device(p['device_id'])
            require(device['host_profile']==p['host_profile'] and device['profile_version']==p['host_profile_version'],'device_profile_changed')
            regenerated=prepare_output(snapshot,dict(request_id=request['request_id'],revision=snapshot['revision'],device_id=device['id'],field_keys=p['field_keys']),
                prepared_output_id=p['prepared_output_id'],host_profile=p['host_profile'],host_profile_version=p['host_profile_version'],expires_at=p['expires_at'],policy=policy,output_format=self.output_format(device))
            require(regenerated==p and len(p['final_utf8'])<=device['max_codepoints'],'output_binding_mismatch')
            tx.ensure_valid()
            require(prepared['expires_at']>tx.now,'output_expired',410)
            payload=parse('output','Confirmation',dict(confirmation_id=str(uuid4()),draft_id=draft_id,revision=snapshot['revision'],actor_id=actor.doctor_id,
                qc_run_id=qc['qc_run_id'],prepared_output_id=p['prepared_output_id'],body_hash=snapshot['body_hash'],output_hash=p['output_hash'],
                device_id=p['device_id'],host_profile=p['host_profile'],host_profile_version=p['host_profile_version'],expires_at=p['expires_at']))
            tx.c.execute(update(ct).where(ct.c.draft_id==draft_id).values(revoked=True))
            tx.c.execute(ct.insert().values(id=payload['confirmation_id'],draft_id=draft_id,revision=snapshot['revision'],payload=payload))
            d=tx.t['drafts']
            tx.c.execute(update(d).where(d.c.id==draft_id).values(confirmation_id=payload['confirmation_id']))
            tx.remember('confirm',request,{'confirmation_id':payload['confirmation_id']})
            tx.audit('confirmed',snapshot['revision'])
            return payload
