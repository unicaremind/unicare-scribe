"""Application boundary over a transactional workflow port; no database imports."""
from ..contracts import parse
from ..ports.workflow import TransactionalWorkflow


class DraftService:
    def __init__(self,workflow:TransactionalWorkflow):
        self.workflow=workflow

    def change(self,actor,draft_id,operation,request):
        definitions={'edit':'EditFields','review':'ReviewFacts','exclude':'ExcludeSource','add':'AddFacts','revise-source':'ReviseSource','assign-source':'AssignSource','edit-medication':'EditMedicationGroup','delete-medication':'DeleteMedicationGroup','create-medication':'CreateMedicationGroup'}
        if operation not in definitions:
            from .errors import ApplicationError
            raise ApplicationError('unknown_operation',422)
        return self.workflow.change(actor,draft_id,operation,parse('requests',definitions[operation],request))

    def undo_source_revision(self,actor,draft_id,request):
        return self.workflow.undo_source_revision(actor,draft_id,parse('requests','UndoSourceRevision',request))

    def undo_medication_delete(self,actor,draft_id,request):
        return self.workflow.undo_medication_delete(actor,draft_id,parse('requests','UndoMedicationDelete',request))

    def recover_initial(self,actor,draft_id,request):
        return self.workflow.recover_initial(actor,draft_id,parse('requests','RecoverInitial',request))

    def prepare(self,actor,draft_id,request):
        return self.workflow.prepare(actor,draft_id,parse('requests','PrepareOutput',request))

    def confirm(self,actor,draft_id,request):
        return self.workflow.confirm(actor,draft_id,parse('requests','Confirm',request))
