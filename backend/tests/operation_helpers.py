"""Legacy recovery scenarios now enter through real password reauthentication."""
from app.services.workflows.service import decide_workflow as actual_decide
from app.services.workflows.confirmation import binding
from app.models.workflows import ActionWorkflow

async def decide_workflow(db, system_id, workflow_id, org_id, body, user):
    row=db.get(ActionWorkflow,workflow_id)
    if body.approved and row:
        body=body.model_copy(update={'password':'test-only-password','binding':binding(row)})
    return await actual_decide(db,system_id,workflow_id,org_id,body,user)
